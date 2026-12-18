"""Experiment runner — the alt-backend side of the alt-agi experiment loop.

Flow per invocation (contract /tmp/experiment-loop-contract.md v1 + v1.1):
  publish catalog → claim (204 → nothing to do) → baseline + variant backtests over the
  claimed window (primary or replication) → per-arm metrics for full / in-sample /
  out-of-sample → POST runner-result. Any exception or the hard deadline → POST
  runner-failure (alt-agi requeues by attempts).

The engine must be a clean checkout at origin/main (ops/experiment-nightly.sh keeps a
dedicated worktree; ``pinned_engine_ref`` re-checks before anything is claimed) and
``engine_ref`` is its full 40-hex sha (provenance only). ``engine_digest`` (contract v1.4,
backtest/engine_digest.py) pins the code + environment + data that produce the numbers;
alt-agi compares it across primary and replication, and the baseline cache is keyed by
(engine_digest, baseline_digest, window). The runner never decides a verdict; alt-agi
computes p-values, deltas and verdicts.
Contract v1.5/v1.6: every arm runs at each fidelity-bracket corner of
``experiment_catalog.corner_set`` (feature-detected from the engine: v1.6 corners
"amb=…|fill=…|exit=…|agi=…", 2 or 3 per claim; v1.5 engines the two ambiguity modes) and
the result carries ``modes`` keyed by corner name; top-level ``arms`` = the first
(all-pessimistic / conservative) corner. The baseline cache key includes the corner. An
up-front estimate (measured seconds per arm-day x days x runs, ``ArmDayRate``) refuses a
claim that cannot fit before the deadline, and a finish-time projection (WorkBudget)
aborts early when a running claim falls behind.
Contract v1.7 forward confirmation: the claim body lists the phases this runner can run
(``{"phases": ["primary", "replication", "forward"]}``; "forward" only with market-data
credentials). A forward claim re-tests a merged promotion on the sessions traded since
the merge: bars for that window are downloaded into FORWARD_DATA_DIR
(backtest/forward_data.py, same downloader / manifest / fingerprinting, never
backtest_data/), then baseline (the old values) vs variant (the promoted values) run at
every required corner with the CURRENT engine (this clean origin/main checkout) in a
child process bound to the forward cache, sized at the experiment's pinned equity (pinned
at the first forward claim when absent), and the result is posted with phase "forward".
Results are BAR_MODELED. Never writes BACKTEST_DATA_DIR; runs go under
BACKTEST_RUNS_DIR (default backtest_runs/experiments/).
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import os
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from datetime import time as dtime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

from backtest.config import RunConfig, config_hash
from backtest.engine_digest import data_digest as compute_data_digest
from backtest.engine_digest import engine_digest as compute_engine_digest
from backtest.experiment_catalog import (
    PESSIMISTIC_CORNER,
    Corner,
    build_catalog,
    build_run_config,
    corner_set,
    engine_features,
    forward_arm_overrides,
    validate_overrides,
    validate_playbook,
)
from backtest.experiment_metrics import (  # noqa: F401 — re-exported
    PROFIT_FACTOR_CAP,
    arm_metrics,
    daily_series,
    segment_metrics,
)

logger = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")
LABEL = "BAR_MODELED"
TOKEN_ENV = "ALT_AGI_EXPERIMENT_RUNNER_TOKEN"
QUIET_START = dtime(7, 30)
QUIET_END = dtime(16, 15)
REPO_ROOT = Path(__file__).resolve().parents[1]
RC_IDLE = 3  # run_once: nothing queued (204); the CLI exits 0
MIN_RUN_MINUTES = 30  # refuse to start with less time than this before the deadline
PHASES = ("primary", "replication", "forward")
# what runners before v1.7 asked for (alt-agi's default when the claim has no body)
LEGACY_PHASES = ("primary", "replication")
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")

Engine = Callable[..., list[Any]]
CandidateFn = Callable[[date, Any], list[Any]]


class DeadlineExceeded(Exception):
    """The run hit its hard deadline (default 07:00 ET) and was aborted."""


class ClaimError(Exception):
    """The claim response could not be interpreted."""


class ReasonedFailure(Exception):
    """A failure with a machine-readable reason: the runner-failure ``error`` starts with
    ``<reason>`` (and ``key=value`` details) so alt-agi can react without parsing prose."""
    reason = "runner_error"

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.details = details

    def failure_text(self) -> str:
        kv = " ".join(f"{k}={v}" for k, v in self.details.items())
        return f"{self.reason}{(' ' + kv) if kv else ''}: {self}"


class WindowTooLong(ReasonedFailure, DeadlineExceeded):
    """The claim's window cannot finish within even a full night (20:05 → deadline), so
    it would fail every night until its attempts run out."""
    reason = "window_too_long"


class EquityUnavailable(ReasonedFailure):
    """The live paper account equity could not be read, or is invalid / stale."""
    reason = "equity_unavailable"


class EquityPinMissing(ReasonedFailure):
    """A replication / forward run has no equity pinned by its primary."""
    reason = "equity_pin_missing"


class AltAgiHTTPError(RuntimeError):
    """alt-agi answered with an HTTP error status (it is reachable)."""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status

    @property
    def definitive(self) -> bool:
        """A 4xx other than 408/429: alt-agi rejected the request itself. 5xx, 408 and
        429 are transient — retry later, never drop the result."""
        return 400 <= self.status < 500 and self.status not in (408, 429)


def is_transient(exc: BaseException) -> bool:
    """Network error, timeout, 5xx, 408 or 429 → keep the result pending and re-post."""
    if isinstance(exc, httpx.TransportError):
        return True
    return isinstance(exc, AltAgiHTTPError) and not exc.definitive


def _p(experiment_id: str) -> str:
    """URL path segment for an experiment id (ids are never trusted raw)."""
    return quote(str(experiment_id), safe="")


# ---------------------------------------------------------------------------
# alt-agi client
# ---------------------------------------------------------------------------


PROOF_CARD_MARKER = "alt-agi-proof-card:"


class AltAgiClient:
    """Thin HTTP client. The token is held only in the Authorization header and is
    never logged or included in error messages."""

    def __init__(self, base_url: str, token: str, *, timeout: float = 30.0,
                 transport: httpx.BaseTransport | None = None) -> None:
        if not token:
            raise ValueError("missing alt-agi token")
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"), timeout=timeout, transport=transport,
            headers={"Authorization": f"Bearer {token}"},
        )

    def close(self) -> None:
        self._http.close()

    def _req(self, method: str, path: str, body: Any = None) -> httpx.Response:
        resp = self._http.request(method, path, json=body)
        if resp.status_code >= 400:
            raise AltAgiHTTPError(
                f"alt-agi {method} {path} → HTTP {resp.status_code}: {resp.text[:500]}",
                resp.status_code)
        return resp

    def put_catalog(self, catalog: dict[str, Any]) -> None:
        self._req("PUT", "/v1/experiments/catalog", catalog)

    def claim(self, phases: Sequence[str] | None = None) -> dict[str, Any] | None:
        """POST /claim with ``{"phases": [...]}`` (contract v1.7) — alt-agi hands out only
        claims of a listed phase. An alt-agi that does not know "forward" answers 422; the
        claim is then retried without it (a forward-only request claims nothing)."""
        body: dict[str, Any] = {"phases": list(phases)} if phases else {}
        try:
            resp = self._req("POST", "/v1/experiments/claim", body)
        except AltAgiHTTPError as exc:
            if exc.status != 422 or not phases or "forward" not in phases:
                raise
            rest = [p for p in phases if p != "forward"]
            logger.warning("alt-agi refused the forward phase (HTTP 422); %s", 
                           f"retrying with {rest}" if rest else "no forward claims")
            if not rest:
                return None
            resp = self._req("POST", "/v1/experiments/claim", {"phases": rest})
        if resp.status_code == 204 or not resp.content:
            return None
        data: dict[str, Any] = resp.json()
        return data

    def post_result(self, experiment_id: str, body: dict[str, Any]) -> None:
        self._req("POST", f"/v1/experiments/{_p(experiment_id)}/runner-result", body)

    def post_failure(self, experiment_id: str, claim_id: str, error: str) -> None:
        self._req("POST", f"/v1/experiments/{_p(experiment_id)}/runner-failure",
                  {"claim_id": claim_id, "error": error[:2000]})

    def get_promotions(self) -> list[dict[str, Any]]:
        data = self._req("GET", "/v1/experiments/promotions").json()
        items: list[dict[str, Any]] = data.get("items", []) if isinstance(data, dict) else []
        return items

    def post_promotion_pr(self, experiment_id: str, pr_url: str) -> None:
        self._req("POST", f"/v1/experiments/{_p(experiment_id)}/promotion-pr",
                  {"pr_url": pr_url})

    def post_promotion_status(self, experiment_id: str, pr_url: str, state: str) -> None:
        self._req("POST", f"/v1/experiments/{_p(experiment_id)}/promotion-status",
                  {"pr_url": pr_url, "state": state})

    def post_alert(self, event: str, text: str, severity: str = "warning",
                   **fields: str) -> None:
        """POST /v1/ops/alerts/worker (alt-agi ops alerts; the promoter principal must be in
        ALT_AGI_WORKER_ALERT_PRINCIPALS). Raises on HTTP errors — callers treat it as
        best effort."""
        self._req("POST", "/v1/ops/alerts/worker",
                  {"text": text[:1000], "event": event, "severity": severity,
                   "environment": "paper", **{k: str(v)[:200] for k, v in fields.items()}})

    def post_skip_replays(self, session_date: str, items: list[dict[str, Any]], *,
                          engine_ref: str | None = None, engine_digest: str | None = None) -> None:
        """POST /v1/analytics/levers/skip-replays (runner principal only): the drift
        monitor's counterfactual replays of breakouts alt-agi's skip levers vetoed."""
        self._req("POST", "/v1/analytics/levers/skip-replays",
                  {"session_date": session_date, "items": items,
                   "engine_ref": (engine_ref or None) and str(engine_ref)[:64],
                   "engine_digest": (engine_digest or None) and str(engine_digest)[:64]})

    def get_levers(self, environment: str = "paper") -> dict[str, Any]:
        """alt-agi's AI lever registry (GET /v1/analytics/levers) — per-lever value verdicts."""
        data = self._req("GET", f"/v1/analytics/levers?environment={_p(environment)}").json()
        if not isinstance(data, dict) or not isinstance(data.get("levers"), list):
            raise AltAgiHTTPError("alt-agi lever registry response has no levers list", 502)
        return data

    def get_proof_markdown(self, experiment_id: str) -> str:
        """alt-agi's proof card rendered for a PR body (GET /proof?format=markdown).

        Server-rendered from stored, server-computed fields only; the agent's hypothesis
        appears in it only when the proposing run read no non-public evidence."""
        text = self._req("GET", f"/v1/experiments/{_p(experiment_id)}/proof?format=markdown").text
        if PROOF_CARD_MARKER not in text:
            raise AltAgiHTTPError("alt-agi proof card markdown has no proof-card marker", 502)
        return text

    # contract v1.7: forward-confirmation reversals
    def get_reversals(self) -> list[dict[str, Any]]:
        data = self._req("GET", "/v1/experiments/reversals").json()
        items: list[dict[str, Any]] = data.get("items", []) if isinstance(data, dict) else []
        return items

    def post_reversal_pr(self, experiment_id: str, pr_url: str) -> None:
        self._req("POST", f"/v1/experiments/{_p(experiment_id)}/reversal-pr",
                  {"pr_url": pr_url})

    def post_reversal_status(self, experiment_id: str, pr_url: str, state: str) -> None:
        self._req("POST", f"/v1/experiments/{_p(experiment_id)}/reversal-status",
                  {"pr_url": pr_url, "state": state})


# ---------------------------------------------------------------------------
# Claim parsing
# ---------------------------------------------------------------------------


@dataclass
class Claim:
    experiment_id: str
    claim_id: str
    phase: str
    start: date
    end: date
    in_sample_end: date
    oos_start: date
    overrides: dict[str, Any]
    catalog_version: str | None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)
    # live paper account equity every arm is sized at (pinned per experiment; set by
    # execute_claim before any engine run — compute_arms refuses a claim without it)
    account_equity: Decimal | None = None
    equity_note: str = ""
    # contract v1.7 forward runs: the old (pre-promotion) values the baseline restores;
    # ``overrides`` then holds the promoted values. None for primary / replication.
    baseline_overrides: dict[str, Any] | None = None
    # regime playbook variant ({"when", "set"}; overrides then empty). Both arms are
    # measured on the sessions where ``when`` held only (backtest/regime.py).
    playbook: dict[str, Any] | None = None

    @property
    def expires_at(self) -> datetime | None:
        v = self.raw.get("claim_expires_at")
        try:
            dt = datetime.fromisoformat(str(v).replace("Z", "+00:00")) if v else None
        except ValueError:
            return None
        return dt if dt is None or dt.tzinfo else None


def _d(v: Any, what: str) -> date:
    try:
        return date.fromisoformat(str(v)[:10])
    except (TypeError, ValueError) as exc:
        raise ClaimError(f"bad {what}: {v!r}") from exc


def split_dates(start: date, end: date, in_sample_frac: float = 0.7) -> tuple[date, date]:
    """(in_sample_end, oos_start) = first 70% / last 30% of NYSE trading days."""
    from backtest.calendar import trading_days  # noqa: PLC0415
    days = trading_days(start, end)
    if len(days) < 2:
        raise ClaimError(f"window {start}..{end} has fewer than 2 trading days")
    # int() (floor) exactly like alt-agi's split, so both sides agree on the boundary
    k = min(max(1, int(len(days) * in_sample_frac)), len(days) - 1)
    return days[k - 1], days[k]


def claim_ids(payload: Any) -> tuple[str | None, str | None]:
    """(experiment_id, claim_id) from a claim payload — the ONE extractor used by both
    parse_claim and the failure path. Values are raw (validated by parse_claim)."""
    if not isinstance(payload, dict):
        return None, None
    exp: dict[str, Any] = (payload["experiment"] if isinstance(payload.get("experiment"), dict)
                           else payload)
    exp_id = exp.get("experiment_id") or exp.get("id") or payload.get("experiment_id")
    claim_id = payload.get("claim_id") or exp.get("claim_id")
    return (str(exp_id) if exp_id else None), (str(claim_id) if claim_id else None)


def parse_claim(payload: dict[str, Any]) -> Claim:
    """Accept the v1.1 claim shape; fall back to experiment.evaluation_plan (v1)."""
    exp_id, claim_id = claim_ids(payload)
    if not exp_id or not claim_id:
        raise ClaimError("claim has no experiment_id / claim_id")
    if not SAFE_ID.match(exp_id):
        raise ClaimError(f"experiment_id {exp_id[:40]!r} is not path-safe")
    exp: dict[str, Any] = (payload["experiment"] if isinstance(payload.get("experiment"), dict)
                           else payload)
    phase = str(payload.get("phase") or exp.get("phase") or "primary")
    if phase not in PHASES:
        raise ClaimError(f"unknown phase {phase[:40]!r}")
    variant = payload.get("variant") or exp.get("variant") or {}
    overrides = variant.get("overrides") if isinstance(variant, dict) else None
    if not isinstance(overrides, dict):
        raise ClaimError("claim has no variant.overrides")
    playbook = variant.get("playbook") if isinstance(variant, dict) else None
    if playbook is not None and (not isinstance(playbook, dict) or overrides):
        raise ClaimError("a playbook claim needs variant.playbook {when, set} and empty overrides")
    baseline_overrides: dict[str, Any] | None = None
    if phase == "forward" and playbook:
        pass  # forward playbook: baseline = no playbook, variant = the playbook
    elif phase == "forward":
        # v1.7: baseline = the old values, variant = the promoted values (alt-agi never
        # hands out a forward claim without an old value for every promoted parameter)
        base = payload.get("baseline")
        baseline_overrides = base.get("overrides") if isinstance(base, dict) else None
        if (not isinstance(baseline_overrides, dict) or not overrides
                or set(baseline_overrides) != set(overrides)):
            raise ClaimError("forward claim needs baseline.overrides (old values) for exactly "
                             "the promoted parameters")
    plan = exp.get("evaluation_plan") or {}
    window = payload.get("window") or plan.get("window") or {}
    if not window.get("start") or not window.get("end"):
        raise ClaimError("claim has no window start/end")
    start, end = _d(window["start"], "window.start"), _d(window["end"], "window.end")
    if end < start:
        raise ClaimError("window end before start")
    if window.get("in_sample_end") and window.get("out_of_sample_start"):
        ise = _d(window["in_sample_end"], "in_sample_end")
        oss = _d(window["out_of_sample_start"], "out_of_sample_start")
    elif window.get("split_date") or plan.get("split_date"):
        oss = _d(window.get("split_date") or plan.get("split_date"), "split_date")
        ise = oss - timedelta(days=1)
    else:
        ise, oss = split_dates(start, end)
    if not (start <= ise < oss <= end):
        raise ClaimError(f"bad split {ise}/{oss} for window {start}..{end}")
    return Claim(
        experiment_id=str(exp_id), claim_id=str(claim_id),
        phase=phase,
        start=start, end=end, in_sample_end=ise, oos_start=oss, overrides=overrides,
        catalog_version=(payload.get("catalog_version")
                         or (variant.get("catalog_version") if isinstance(variant, dict)
                             else None)),
        raw=payload, baseline_overrides=baseline_overrides, playbook=playbook or None,
    )


def phase_dir(claim: Claim) -> str:
    """Per-claim work directory name: the phase, or ``forward-<window end>`` (a promoted
    experiment gets a forward claim every few weeks; each keeps its own results)."""
    return f"forward-{claim.end.isoformat()}" if claim.phase == "forward" else claim.phase


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Provenance: engine ref, data digest, baseline cache
# ---------------------------------------------------------------------------


_SHA40 = re.compile(r"^[0-9a-f]{40}$")
_SHA64 = re.compile(r"^[0-9a-f]{64}$")


class UncleanCheckout(Exception):
    """The engine checkout is not a clean tree at origin/main — refuse to benchmark."""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True, timeout=30).stdout


def pinned_engine_ref(repo: Path = REPO_ROOT) -> str:
    """Full 40-hex sha of a CLEAN checkout whose HEAD is origin/main; else raise.

    Defense in depth behind ops/experiment-nightly.sh (which prepares the dedicated
    runner worktree): results must be reproducible from the reported sha alone, so a
    working copy with local changes, untracked files or a non-main HEAD never runs.
    """
    try:
        head = _git(repo, "rev-parse", "HEAD").strip()
        main = _git(repo, "rev-parse", "refs/remotes/origin/main").strip()
        dirty = _git(repo, "status", "--porcelain").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        raise UncleanCheckout(f"cannot inspect git checkout {repo}: {exc}") from exc
    problems = []
    if dirty:
        problems.append(f"{len(dirty.splitlines())} uncommitted/untracked paths")
    if head != main:
        problems.append(f"HEAD {head[:12]} != origin/main {main[:12]}")
    if not _SHA40.match(head):
        problems.append(f"HEAD {head!r} is not a 40-hex sha")
    if problems:
        raise UncleanCheckout(f"{repo}: " + "; ".join(problems)
                              + " (run via ops/experiment-nightly.sh)")
    return head


def describe_ref(repo: Path = REPO_ROOT) -> str:
    """Informational ref for local-only output (--print-catalog / --dry-run): never
    posted to alt-agi."""
    try:
        sha = _git(repo, "rev-parse", "HEAD").strip()
        dirty = _git(repo, "status", "--porcelain").strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return f"{sha}-dirty" if dirty else sha


def data_manifest_digest(data_root: Path | None = None) -> str | None:
    """Data digest of BACKTEST_DATA_DIR (manifest + per-file fingerprint; None when there
    is no manifest → no caching). See backtest.engine_digest.data_digest."""
    return compute_data_digest(data_root)


def baseline_digest(cfg: RunConfig) -> str:
    """sha256 of the baseline's effective StrategyParams (contract v1.3) plus the sizing
    equity and compounding flag (account scale), independent of the run window / name so
    primary and replication share it — a replication sized at a different equity shows up
    as "baseline changed" at alt-agi and fails closed."""
    eff = {**dataclasses.asdict(cfg.params), "initial_equity": str(cfg.initial_equity),
           "compounding": bool(cfg.compounding)}
    blob = json.dumps(eff, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()


def baseline_cache_key(cfg: RunConfig, engine_digest: str,
                       ambiguity_mode: str | None = None, corner: str | None = None) -> str:
    """Contract v1.4: (engine_digest, baseline_digest, window) + v1.5 ambiguity_mode /
    v1.6 corner name. The engine digest already covers the code, environment and data
    manifest; engine_ref is deliberately absent so an unrelated commit on main does not
    invalidate the cache. The mode / corner is keyed explicitly (not only through
    baseline_digest); neither (engine without brackets) keeps the v1.4 key."""
    key: dict[str, Any] = {"engine_digest": engine_digest,
                           "baseline_digest": baseline_digest(cfg),
                           "start": cfg.start.isoformat(), "end": cfg.end.isoformat()}
    if ambiguity_mode is not None:
        key["ambiguity_mode"] = ambiguity_mode
    if corner is not None:
        key["corner"] = corner
    blob = json.dumps(key, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


_TRADE_KEYS = ("r_multiple", "net_pnl", "side", "commission", "fees", "slippage_cost")


def _dump_days(days: list[Any]) -> list[dict[str, Any]]:
    return [{"date": str(d.date), "equity_start": str(d.equity_start),
             "equity_end": str(d.equity_end),
             "trades": [{k: str(getattr(t, k)) for k in _TRADE_KEYS} for t in d.trades]}
            for d in days]


def _load_days(raw: list[dict[str, Any]]) -> list[Any]:
    return [SimpleNamespace(date=d["date"], equity_start=Decimal(d["equity_start"]),
                            equity_end=Decimal(d["equity_end"]),
                            trades=[SimpleNamespace(**t) for t in d["trades"]])
            for d in raw]


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, sort_keys=True))
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Scheduling guards
# ---------------------------------------------------------------------------


def _is_trading_day(d: date) -> bool:
    from backtest.calendar import is_trading_day  # noqa: PLC0415
    return is_trading_day(d)


def in_quiet_hours(now: datetime, is_trading_day: Callable[[date], bool] = _is_trading_day,
                   ) -> bool:
    """True during 07:30–16:15 ET on NYSE trading days (the live worker's hours)."""
    et = now.astimezone(ET)
    return is_trading_day(et.date()) and QUIET_START <= et.time() < QUIET_END


def parse_deadline_hhmm(hhmm: str) -> dtime:
    """--deadline-et value; a deadline inside the live hours 07:30-16:15 is rejected."""
    try:
        h, m = (int(x) for x in hhmm.split(":"))
        t = dtime(h, m)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"deadline {hhmm!r} is not HH:MM") from exc
    if QUIET_START <= t < QUIET_END:
        raise ValueError(f"deadline {hhmm} is inside the live hours 07:30-16:15 ET")
    return t


def next_quiet_start(now: datetime,
                     is_trading_day: Callable[[date], bool] = _is_trading_day) -> datetime:
    """The next 07:30 ET on a NYSE trading day at or after now."""
    et = now.astimezone(ET)
    d = et.date()
    for _ in range(15):
        start = datetime.combine(d, QUIET_START, tzinfo=ET)
        if start >= et and is_trading_day(d):
            return start
        d += timedelta(days=1)
    return datetime.combine(d, QUIET_START, tzinfo=ET)  # pragma: no cover


def next_deadline(now: datetime, hhmm: str = "07:00", max_hours: float | None = None,
                  is_trading_day: Callable[[date], bool] = _is_trading_day) -> datetime:
    """min(next hhmm ET after now, next trading-day 07:30 ET, now + max_hours).

    The live-hours cap matters for a start between the requested deadline and 07:30
    (e.g. a launchd job fired on wake at 07:15): the next hhmm is tomorrow, the run
    must still stop before today's session.
    """
    t = parse_deadline_hhmm(hhmm)
    et = now.astimezone(ET)
    dl = et.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
    if dl <= et:
        dl += timedelta(days=1)
    dl = min(dl, next_quiet_start(et, is_trading_day))
    if max_hours is not None:
        dl = min(dl, et + timedelta(hours=max_hours))
    return dl


NIGHTLY_START = dtime(20, 5)  # launchd start (ops/launchd), local = US/Eastern


def full_night_seconds(now: datetime, deadline: datetime) -> float:
    """The longest a claim could ever run: from the nightly 20:05 ET start to the
    deadline's clock time (at least what is left tonight)."""
    d = deadline.astimezone(ET)
    start = datetime.combine(d.date() - timedelta(days=1), NIGHTLY_START, tzinfo=ET)
    return max((d - start).total_seconds(), (deadline - now).total_seconds())


def too_close_to_deadline(now: datetime, deadline: datetime) -> bool:
    return deadline - now < timedelta(minutes=MIN_RUN_MINUTES)


# ---------------------------------------------------------------------------
# Live account equity (account scale): source + per-experiment pin
# ---------------------------------------------------------------------------
#
# Source: the alt-backend api pod's read-only GET /api/v1/live/account (127.0.0.1:18849 on
# the deploy host). It proxies Alpaca's GET /v2/account — the account whose equity live
# sizes from (orb_portfolio.effective_equity; no capital ceiling is configured). The runner
# never talks to Alpaca itself and gets no new write power: the endpoint is read-only and
# authenticated with the reader key (vault_agent_api_key, AGENT_API_KEY on the pods). The
# reader export (/api/v1/intelligence-export) and alt-agi PORTFOLIO snapshots carry no
# equity ("Account equity requires Alpaca API"), so they cannot serve.

EQUITY_URL_ENV = "ALTOGUARDA_API_URL"            # default http://127.0.0.1:18849
EQUITY_KEY_ENV = "ALTOGUARDA_API_READER_KEY"     # = vault_agent_api_key
EQUITY_PATH = "/api/v1/live/account"
EQUITY_PIN_DIR = "equity-pins"


def parse_account_equity(payload: Any, now: datetime,
                         is_trading_day: Callable[[date], bool]) -> tuple[Decimal, str]:
    """Validate a /api/v1/live/account body → (equity, as_of). Raises EquityUnavailable.

    Requires status == "ACTIVE" and a positive finite equity. Freshness cannot be judged:
    the pod stamps ``as_of`` with its own fetch time (it proxies Alpaca live), so a stale
    upstream value is indistinguishable from a fresh one — the guarantees are only that the
    pod answered 200 now with an ACTIVE account. ``as_of`` is recorded as provenance."""
    if not isinstance(payload, dict):
        raise EquityUnavailable("account response is not an object")
    status = payload.get("status")
    if status != "ACTIVE":
        raise EquityUnavailable(f"account status {status!r} is not ACTIVE")
    try:
        eq = Decimal(str(payload.get("equity")))
    except (InvalidOperation, ValueError) as exc:
        raise EquityUnavailable(f"equity {payload.get('equity')!r} is not a number") from exc
    if not eq.is_finite() or eq <= 0:
        raise EquityUnavailable(f"equity {eq} is not positive")
    as_of = str(payload.get("as_of") or now.isoformat())
    return eq.quantize(Decimal("0.01")), as_of


def fetch_live_equity(now: datetime, is_trading_day: Callable[[date], bool], *,
                      transport: httpx.BaseTransport | None = None) -> tuple[Decimal, str]:
    """Read the live paper account equity from the api pod (see the block comment)."""
    key = os.environ.get(EQUITY_KEY_ENV, "").strip()
    if not key:
        raise EquityUnavailable(f"{EQUITY_KEY_ENV} is not set (the api pod's reader key)")
    base = os.environ.get(EQUITY_URL_ENV, "http://127.0.0.1:18849").rstrip("/")
    try:
        with httpx.Client(timeout=15.0, transport=transport) as c:
            r = c.get(base + EQUITY_PATH, headers={"Authorization": f"Bearer {key}"})
    except httpx.HTTPError as exc:
        raise EquityUnavailable(f"{base}{EQUITY_PATH} unreachable: "
                                f"{type(exc).__name__}") from exc
    if r.status_code != 200:
        raise EquityUnavailable(f"{base}{EQUITY_PATH} answered HTTP {r.status_code}",
                                http_status=r.status_code)
    try:
        payload = r.json()
    except ValueError as exc:
        raise EquityUnavailable("account response is not JSON") from exc
    return parse_account_equity(payload, now, is_trading_day)


def _default_pin_dir() -> Path:
    state: Path = STATE_DIR
    return state / EQUITY_PIN_DIR


def _pin_path(pin_dir: Path, experiment_id: str) -> Path:
    if not SAFE_ID.match(experiment_id):
        raise ClaimError(f"unsafe experiment_id {experiment_id!r}")
    return pin_dir / f"{experiment_id}.json"


def load_equity_pin(pin_dir: Path, experiment_id: str) -> dict[str, Any] | None:
    path = _pin_path(pin_dir, experiment_id)
    if not path.exists():
        return None
    raw: dict[str, Any] = json.loads(path.read_text())
    eq = Decimal(str(raw["equity"]))
    if not eq.is_finite() or eq <= 0:
        raise EquityPinMissing(f"equity pin {path} is invalid ({eq})")
    return raw


def resolve_account_equity(claim: Claim, *, pin_dir: Path, now: datetime,
                           is_trading_day: Callable[[date], bool],
                           fetch: Callable[[], tuple[Decimal, str]]) -> tuple[Decimal, str]:
    """The equity this experiment is sized at: its pin when one exists (every phase), else
    — primary, or a v1.7 forward run — the live equity now, pinned before any engine run.
    A replication without a pin fails closed (never a silent $100k fallback): it must be
    sized exactly like its primary.

    Forward runs reuse the experiment's pin when this runner pinned one at the primary;
    otherwise (primary ran elsewhere / before equity pinning) the live equity is pinned at
    the FIRST forward claim and every later forward window of that experiment reuses it,
    so successive forward results stay comparable. Both arms of a run always share it."""
    pin = load_equity_pin(pin_dir, claim.experiment_id)
    if pin is not None:
        eq = Decimal(str(pin["equity"]))
        return eq, (f"account equity {eq} pinned {pin.get('pinned_at')} (live as_of "
                    f"{pin.get('as_of')}, {pin.get('source')}); compounding off")
    if claim.phase == "replication":
        raise EquityPinMissing(
            f"no equity pinned for {claim.experiment_id} (its primary ran elsewhere or "
            f"before equity pinning); the {claim.phase} cannot be sized like the primary")
    eq, as_of = fetch()
    rec = {"experiment_id": claim.experiment_id, "equity": str(eq), "as_of": as_of,
           "source": f"api {EQUITY_PATH}", "pinned_at": now.isoformat(), "label": LABEL,
           "pinned_by_phase": claim.phase}
    _write_json(_pin_path(pin_dir, claim.experiment_id), rec)
    return eq, (f"account equity {eq} pinned {rec['pinned_at']} (live as_of {as_of}, "
                f"{rec['source']}); compounding off")


# ---------------------------------------------------------------------------
# Running arms
# ---------------------------------------------------------------------------


def _default_engine(config: RunConfig, output_dir: Path,
                    candidate_fn: CandidateFn | None = None) -> list[Any]:
    from backtest.engine import run_backtest  # noqa: PLC0415
    return run_backtest(config, output_dir, candidate_fn=candidate_fn)


def _default_candidates(d: date, params: Any) -> list[Any]:
    from backtest.universe import build_candidates  # noqa: PLC0415
    return build_candidates(d, params)


def _minute_symbols(d: date) -> set[str] | None:
    from backtest.cache import DATA_ROOT  # noqa: PLC0415
    path = DATA_ROOT / "minute" / str(d.year) / f"{d.isoformat()}.parquet"
    if not path.exists():
        return None
    try:
        import pyarrow.parquet as pq  # noqa: PLC0415
        col = pq.read_table(path, columns=["symbol"]).column("symbol")
        return {str(s) for s in col.to_pylist()}
    except Exception:  # noqa: BLE001 — coverage is informational only
        return None


@dataclass
class ArmStats:
    candidates: int = 0
    missing_minute_bars: int = 0
    cache_hit: bool = False


PROJECTION_MIN_DAYS = 5    # simulated days before the finish-time projection is trusted
PROJECTION_SAFETY = 1.10   # margin on the projected remaining time


class WorkBudget:
    """Finish-time projection over every engine run a claim still needs.

    With two ambiguity modes a claim runs up to four arms (baseline + variant per mode,
    minus cached baselines), roughly double the v1.4 work. Each simulated day the runner
    projects ``now + remaining_days * seconds_per_day * PROJECTION_SAFETY`` (rate measured
    over all days simulated so far in this claim, across arms and modes) and aborts with
    DeadlineExceeded as soon as the projection passes the deadline, instead of burning
    the night and dying at the deadline. ``days`` = trading days of the window; progress
    inside a run is the position of the simulated date in that list, so days the engine
    skips (macro blackout, no candidates) do not distort the rate.
    """

    def __init__(self, *, deadline: datetime, now: Callable[[], datetime], days: list[date],
                 runs: int) -> None:
        self.deadline, self.now, self.days = deadline, now, days
        self.total = len(days) * max(runs, 0)
        self.completed_runs = 0
        self.started: datetime | None = None

    def start_run(self) -> None:
        if self.started is None:
            self.started = self.now()

    def finish_run(self) -> None:
        self.completed_runs += 1

    def done_units(self, d: date) -> int:
        import bisect  # noqa: PLC0415
        return self.completed_runs * len(self.days) + bisect.bisect_left(self.days, d)

    def projected_finish(self, d: date) -> datetime | None:
        """Projected end of all remaining runs, or None before PROJECTION_MIN_DAYS."""
        if self.started is None:
            return None
        done = self.done_units(d)
        if done < PROJECTION_MIN_DAYS:
            return None
        t = self.now()
        per_day = (t - self.started).total_seconds() / done
        remaining = max(self.total - done, 0) * per_day * PROJECTION_SAFETY
        return t + timedelta(seconds=remaining)

    def check(self, d: date) -> None:
        proj = self.projected_finish(d)
        if proj is not None and proj > self.deadline:
            done = self.done_units(d)
            raise DeadlineExceeded(
                f"projected finish {proj.isoformat()} is after the deadline "
                f"{self.deadline.isoformat()} ({done}/{self.total} arm-days done at sim day "
                f"{d}); aborted early")


RATE_FILE = "arm-day-rate.json"
RATE_ENV = "EXPERIMENT_SECONDS_PER_ARM_DAY"  # seed / override for the up-front estimate


@dataclass
class ArmDayRate:
    """Measured wall-clock seconds per simulated arm-day (one engine run over one trading
    day), persisted under runs_dir so the next claim can be estimated BEFORE it starts:
    ``days x runs x seconds_per_arm_day x PROJECTION_SAFETY`` where runs = corners
    (variants) + uncached baselines. Updated after every completed claim (mean of the old
    value and the new measurement); ``EXPERIMENT_SECONDS_PER_ARM_DAY`` overrides it."""
    seconds_per_arm_day: float | None = None

    @classmethod
    def load(cls, runs_dir: Path) -> ArmDayRate:
        env = os.environ.get(RATE_ENV, "").strip()
        if env:
            try:
                return cls(max(0.0, float(env)))
            except ValueError:
                logger.warning("%s=%r is not a number; ignored", RATE_ENV, env)
        try:
            raw = json.loads((runs_dir / RATE_FILE).read_text())
            return cls(float(raw["seconds_per_arm_day"]))
        except (OSError, ValueError, KeyError, TypeError):
            return cls()

    def estimate_seconds(self, days: int, runs: int) -> float | None:
        if self.seconds_per_arm_day is None:
            return None
        return days * runs * self.seconds_per_arm_day * PROJECTION_SAFETY

    def record(self, budget: WorkBudget, runs_dir: Path) -> None:
        units = budget.completed_runs * len(budget.days)
        if budget.started is None or units < PROJECTION_MIN_DAYS:
            return
        measured = max(0.0, (budget.now() - budget.started).total_seconds() / units)
        old = self.seconds_per_arm_day
        self.seconds_per_arm_day = measured if old is None else (old + measured) / 2
        _write_json(runs_dir / RATE_FILE, {"seconds_per_arm_day": self.seconds_per_arm_day,
                                           "last_measured": measured, "label": LABEL})


def run_arm(config: RunConfig, out_dir: Path, *, engine: Engine, base_candidates: CandidateFn,
            deadline: datetime, now: Callable[[], datetime],
            minute_symbols: Callable[[date], set[str] | None] | None,
            is_trading_day: Callable[[date], bool] = _is_trading_day,
            budget: WorkBudget | None = None,
            ) -> tuple[list[Any], ArmStats]:
    stats = ArmStats()
    if budget is not None:
        budget.start_run()

    def candidate_fn(d: date, params: Any) -> list[Any]:
        t = now()
        if t >= deadline:
            raise DeadlineExceeded(f"deadline {deadline.isoformat()} reached at {d}")
        if in_quiet_hours(t, is_trading_day):
            raise DeadlineExceeded(f"live hours reached at {t.isoformat()} (sim day {d})")
        if budget is not None:
            budget.check(d)
        cands = base_candidates(d, params)
        stats.candidates += len(cands)
        if minute_symbols is not None and cands:
            syms = minute_symbols(d)
            if syms is not None:
                stats.missing_minute_bars += sum(1 for c in cands if c.symbol not in syms)
        return cands

    days = engine(config, out_dir, candidate_fn=candidate_fn)
    if now() >= deadline:
        raise DeadlineExceeded(f"deadline {deadline.isoformat()} reached")
    if budget is not None:
        budget.finish_run()
    return days, stats


@dataclass
class RunnerDeps:
    engine: Engine = _default_engine
    base_candidates: CandidateFn = _default_candidates
    minute_symbols: Callable[[date], set[str] | None] | None = _minute_symbols
    now: Callable[[], datetime] = lambda: datetime.now(ET)
    engine_ref: Callable[[], str] = pinned_engine_ref
    data_digest: Callable[[], str | None] = data_manifest_digest
    engine_digest: Callable[[str | None], str] = compute_engine_digest
    pinned_arms: Callable[[Claim, Path, datetime], dict[str, Any]] = \
        lambda claim, runs_dir, deadline: run_pinned_arms(claim, runs_dir, deadline)
    is_trading_day: Callable[[date], bool] = _is_trading_day
    # contract v1.5/v1.6: the corners every arm of a claim runs at (from its overrides);
    # () = engine without brackets (one plain run, result provisional at alt-agi)
    corners: Callable[[Any], tuple[Corner, ...]] = \
        lambda overrides: corner_set(overrides, engine_features())
    # account scale: live paper equity source and the per-experiment pin directory
    fetch_equity: Callable[[datetime, Callable[[date], bool]], tuple[Decimal, str]] = \
        fetch_live_equity
    equity_pin_dir: Callable[[], Path] = lambda: _default_pin_dir()
    # contract v1.7 forward runs: separate bar cache, its download and the arms (both in
    # child processes bound to that cache; see backtest/forward_data.py)
    forward_data_dir: Callable[[], Path] = lambda: _default_forward_dir()
    forward_download: Callable[[Claim, Path, datetime], dict[str, Any]] = \
        lambda claim, fdir, deadline: run_forward_download(claim, fdir, deadline)
    forward_arms: Callable[[Claim, Path, datetime, Path], dict[str, Any]] = \
        lambda claim, runs_dir, deadline, fdir: run_forward_arms(claim, runs_dir, deadline, fdir)


def _window_days(start: date, end: date, is_trading_day: Callable[[date], bool]) -> list[date]:
    out, d = [], start
    while d <= end:
        if is_trading_day(d):
            out.append(d)
        d += timedelta(days=1)
    return out


def _v15_mode(c: Corner | None) -> str | None:
    """v1.5 corner ("conservative"/"optimistic", ambiguity only) → its mode; else None."""
    if c is not None and len(c.settings) == 1 and c.settings[0][0] == "ambiguity_mode":
        return c.settings[0][1]
    return None


def compute_arms(claim: Claim, *, runs_dir: Path, deadline: datetime,
                 deps: RunnerDeps, catalog_version: str,
                 require_clean: bool = True) -> dict[str, Any]:
    """Validate the claim against THIS tree's catalog, run both arms and compute the
    metrics: the code-dependent part of the runner-result body. Runs in-process for
    primaries and inside the pinned worktree (``experiment-arm``) for replications.

    Contract v1.5/v1.6: both arms run at every corner of ``deps.corners(overrides)`` and
    the part carries ``modes`` keyed by corner name; top-level ``arms`` and the config
    hashes / baseline_digest are the first (all-pessimistic) corner. Without brackets only
    ``arms`` is produced (alt-agi marks the verdict provisional)."""
    if claim.catalog_version and claim.catalog_version != catalog_version:
        raise ValueError(f"catalog_version mismatch: claim {claim.catalog_version[:12]} vs "
                         f"runner {catalog_version[:12]}")
    base_ov: dict[str, Any] | None
    var_ov: dict[str, Any] | None
    if claim.playbook:
        # regime playbook: baseline = production, variant = production + the playbook on
        # its regime sessions (forward too: the backtest preset never holds a playbook)
        if claim.overrides:
            raise ValueError("a playbook claim has empty overrides")
        _, _, errors = validate_playbook(claim.playbook)
        if errors:
            raise ValueError("playbook rejected by runner catalog: " + "; ".join(errors))
        base_ov, var_ov = None, None
    elif claim.phase == "forward":
        # v1.7: the current preset already holds the promoted values; each arm overrides
        # only what differs from it (baseline: the old values)
        base_ov, var_ov, errors = forward_arm_overrides(claim.baseline_overrides,
                                                        claim.overrides)
        if errors:
            raise ValueError("forward values rejected by runner catalog: " + "; ".join(errors))
    else:
        base_ov, var_ov = None, claim.overrides
        _, errors = validate_overrides(claim.overrides)
        if errors:
            raise ValueError("overrides rejected by runner catalog: " + "; ".join(errors))
    corners: tuple[Corner, ...] = tuple(deps.corners(
        (claim.playbook or {}).get("set") if claim.playbook else claim.overrides))
    if len(corners) == 1:
        raise ValueError("a bracketed run needs >= 2 corners (contract v1.6)")
    if corners and _v15_mode(corners[0]) not in (None, "conservative"):
        raise ValueError(f"v1.5 corners {[c.name for c in corners]} must start with "
                         "conservative")
    run_corners: list[Corner | None] = list(corners) if corners else [None]

    if claim.account_equity is None:
        raise EquityPinMissing("claim has no account equity (account scale); refusing to "
                               "size at a default equity")
    equity = claim.account_equity

    def _cfgs(c: Corner | None) -> tuple[RunConfig, RunConfig]:
        mode = _v15_mode(c)
        corner = None if c is None or mode is not None else c
        return (build_run_config(base_ov, claim.start, claim.end, "experiment-baseline", mode,
                                 corner, account_equity=equity),
                build_run_config(var_ov, claim.start, claim.end,
                                 "experiment-variant", mode, corner, account_equity=equity,
                                 playbook=claim.playbook))

    def _key_name(c: Corner | None) -> str:
        return "plain" if c is None else c.name

    cfgs = {_key_name(c): _cfgs(c) for c in run_corners}
    ref = deps.engine_ref()
    if require_clean and not _SHA40.match(ref):
        raise UncleanCheckout(f"engine_ref {ref!r} is not a clean 40-hex git sha")
    digest = deps.data_digest()
    edigest = deps.engine_digest(digest)
    if not _SHA64.match(edigest):
        raise ValueError(f"engine_digest {edigest!r} is not 64 hex")
    notes: list[str] = []

    # Playbook claims are measured on the regime sessions only (both arms, every segment).
    metric_day = deps.is_trading_day
    regime_days: set[str] = set()
    if claim.playbook:
        from backtest.regime import regime_flags  # noqa: PLC0415
        when = str(claim.playbook["when"])
        sessions = _window_days(claim.start, claim.end, deps.is_trading_day)
        flags = regime_flags(claim.start, claim.end, sessions)
        regime_days = {d.isoformat() for d, f in flags.items() if f.get(when)}
        if not regime_days:
            # alt-agi treats this code as "nothing to measure yet" (window checked, no attempt
            # consumed) — expected for forward windows while the regime never occurred
            raise ValueError(f"NO_REGIME_SESSIONS: no {when} sessions in {claim.start}..{claim.end} "
                             "— a playbook for this condition cannot be measured on this window")

        def metric_day(d: date) -> bool:
            return deps.is_trading_day(d) and d.isoformat() in regime_days

        notes.append(f"regime playbook {when}: both arms measured on the {len(regime_days)} "
                     f"of {len(sessions)} sessions where {when} held (point-in-time SPY / "
                     "VIXY daily bars)")

    def _in_regime(day: Any) -> bool:
        return str(day)[:10] in regime_days

    # baseline (cached by engine_digest + baseline_digest + window + corner)
    cacheable = digest is not None and bool(_SHA40.match(ref))
    if not cacheable:
        notes.append("baseline not cached (no data manifest or unpinned engine)")
    keys: dict[str, str] = {}
    for c in run_corners:
        mode = _v15_mode(c)
        keys[_key_name(c)] = baseline_cache_key(
            cfgs[_key_name(c)][0], edigest, mode,
            None if c is None or mode is not None else c.name)
    cached = {k: cacheable and (runs_dir / "baselines" / keys[k][:24] / "days.json").exists()
              for k in keys}
    days = _window_days(claim.start, claim.end, deps.is_trading_day)
    runs = sum(1 for k in keys if not cached[k]) + len(keys)
    rate = ArmDayRate.load(runs_dir)
    est = rate.estimate_seconds(len(days), runs)
    if est is not None:
        finish = deps.now() + timedelta(seconds=est)
        notes.append(f"estimate: {runs} engine runs x {len(days)} days at "
                     f"{rate.seconds_per_arm_day:.2f} s/arm-day = {est / 3600:.2f} h")
        night = full_night_seconds(deps.now(), deadline)
        if est > night:
            raise WindowTooLong(
                f"{runs} runs x {len(days)} days x {rate.seconds_per_arm_day:.2f} s/arm-day "
                f"x {PROJECTION_SAFETY} cannot finish within a full night "
                f"({night / 3600:.2f} h); shorten the window",
                estimated_hours=f"{est / 3600:.2f}", available_hours=f"{night / 3600:.2f}",
                runs=runs, days=len(days))
        if finish > deadline:
            raise DeadlineExceeded(
                f"estimated finish {finish.isoformat()} ({runs} runs x {len(days)} days x "
                f"{rate.seconds_per_arm_day:.2f} s x {PROJECTION_SAFETY}) is after the "
                f"deadline {deadline.isoformat()}; not started")
    budget = WorkBudget(deadline=deadline, now=deps.now, days=days, runs=runs)

    def run(cfg: RunConfig, out: Path) -> tuple[list[Any], ArmStats]:
        return run_arm(cfg, out, engine=deps.engine, base_candidates=deps.base_candidates,
                       deadline=deadline, now=deps.now, minute_symbols=deps.minute_symbols,
                       is_trading_day=deps.is_trading_day, budget=budget)

    arms_by_corner: dict[str, dict[str, Any]] = {}
    for c in run_corners:
        k = _key_name(c)
        base_cfg, var_cfg = cfgs[k]
        tag = "" if c is None else f" [{c.name}]"
        sfx = "" if c is None else "-" + (_v15_mode(c) or keys[k][:12])
        bdir = runs_dir / "baselines" / keys[k][:24]
        cache_file = bdir / "days.json"
        if cached[k]:
            base_days = _load_days(json.loads(cache_file.read_text()))
            base_stats = ArmStats(cache_hit=True)
            meta = (json.loads((bdir / "meta.json").read_text())
                    if (bdir / "meta.json").exists() else {})
            base_stats.candidates = int(meta.get("candidates", 0))
            base_stats.missing_minute_bars = int(meta.get("missing_minute_bars", 0))
            notes.append(f"baseline cache hit {keys[k][:12]}{tag}")
        else:
            base_days, base_stats = run(
                base_cfg, bdir if cacheable
                else runs_dir / claim.experiment_id / phase_dir(claim) / f"baseline{sfx}")
            if cacheable:
                _write_json(bdir / "meta.json", {
                    "config_hash": config_hash(base_cfg), "start": claim.start.isoformat(),
                    "end": claim.end.isoformat(), "engine_digest": edigest,
                    "baseline_digest": baseline_digest(base_cfg), "engine_ref": ref,
                    "data_manifest": digest, "ambiguity_mode": _v15_mode(c),
                    "corner": None if c is None else c.name,
                    "candidates": base_stats.candidates,
                    "missing_minute_bars": base_stats.missing_minute_bars, "label": LABEL})
                _write_json(cache_file, _dump_days(base_days))

        var_days, var_stats = run(
            var_cfg, runs_dir / claim.experiment_id / phase_dir(claim) / f"variant{sfx}")
        for name, st in (("baseline", base_stats), ("variant", var_stats)):
            if st.missing_minute_bars:
                notes.append(f"{name}{tag}: {st.missing_minute_bars}/{st.candidates} "
                             "candidates had no cached minute bars (recorded as NO_TRIGGER)")
        if claim.playbook:
            base_days = [dr for dr in base_days if _in_regime(dr.date)]
            var_days = [dr for dr in var_days if _in_regime(dr.date)]
        arms_by_corner[k] = {"baseline": arm_metrics(base_days, claim, metric_day),
                             "variant": arm_metrics(var_days, claim, metric_day)}
    rate.record(budget, runs_dir)

    feats = engine_features()
    if feats.live_entry:
        notes.append("production entries follow the live-parity path (backtest/live_entry.py);"
                     " remaining baseline-vs-live gaps: catalog fidelity")
    else:
        notes.append("production_confirm_limit entries are modelled as stop entries at the OR "
                     "boundary; rs/range filters, sector cap, VIX/alt-agi regime, macro "
                     "blackout and SPY<SMA200 haircut are not modelled (see catalog "
                     "not_backtestable)")
    if corners and all(_v15_mode(c) for c in corners):
        notes.append("ambiguity modes: every arm ran under "
                     + " and ".join(c.name for c in corners) + "; top-level arms = "
                     + corners[0].name)
    elif corners:
        notes.append("fidelity bracket corners: every arm ran at "
                     + ", ".join(c.name for c in corners) + "; top-level arms = "
                     + corners[0].name)
    else:
        notes.append("ambiguity robustness unavailable: engine has no ambiguity_mode, only "
                     "arms posted")
    notes.append("data: Alpaca SIP bars (live RVOL is IEX)")
    if claim.phase == "forward" and claim.playbook:
        notes.append("forward: baseline = production without the playbook, variant = the "
                     "promoted playbook " + json.dumps(claim.playbook, sort_keys=True))
    elif claim.phase == "forward":
        old_v = json.dumps(claim.baseline_overrides, sort_keys=True)
        new_v = json.dumps(claim.overrides, sort_keys=True)
        notes.append(f"forward: baseline = old values {old_v}, variant = promoted values {new_v}"
                     f" on the current preset (arm overrides: baseline "
                     f"{json.dumps(base_ov, sort_keys=True)}, variant "
                     f"{json.dumps(var_ov, sort_keys=True)})")
    notes.append(claim.equity_note or f"account equity {equity}; compounding off")
    first = _key_name(run_corners[0])
    base_cfg, var_cfg = cfgs[first]
    part: dict[str, Any] = {
        "engine_ref": ref,
        "engine_digest": edigest,
        "catalog_version": catalog_version,
        "baseline_config_hash": config_hash(base_cfg),
        "variant_config_hash": config_hash(var_cfg),
        "baseline_digest": baseline_digest(base_cfg),
        "arms": arms_by_corner[first],
        "notes": notes,
    }
    if corners:
        part["modes"] = {c.name: arms_by_corner[c.name] for c in corners}
    return part


PART_KEYS = ("engine_ref", "engine_digest", "catalog_version", "baseline_config_hash",
             "variant_config_hash", "baseline_digest", "arms", "notes")
OPTIONAL_PART_KEYS = ("modes",)  # v1.5/v1.6; absent from engines without brackets
MAX_CORNERS = 16
_CORNER_NAME = re.compile(r"^[A-Za-z0-9_.:=|,+-]{1,120}$")  # alt-agi RunnerResult


def check_modes(part: dict[str, Any]) -> None:
    """``modes`` shape alt-agi accepts: v1.5 exactly {conservative, optimistic} with
    arms == modes.conservative; v1.6 2..16 corners with valid names and arms == the first
    (all-pessimistic) corner."""
    modes = part.get("modes")
    if modes is None:
        return
    from backtest.experiment_catalog import AMBIGUITY_MODES  # noqa: PLC0415
    if not isinstance(modes, dict) or not 2 <= len(modes) <= MAX_CORNERS:
        raise ValueError(f"modes must have 2..{MAX_CORNERS} corners")
    bad = [n for n in modes if not isinstance(n, str) or not _CORNER_NAME.match(n)]
    if bad:
        raise ValueError(f"invalid corner names {bad[:3]}")
    v15 = set(modes) & set(AMBIGUITY_MODES)
    if v15 and set(modes) != set(AMBIGUITY_MODES):
        raise ValueError(f"v1.5 modes must have exactly {list(AMBIGUITY_MODES)}")
    # the reference corner by name (JSON round-trips may reorder keys)
    ref = "conservative" if v15 else PESSIMISTIC_CORNER.name
    if ref not in modes:
        raise ValueError(f"modes must include the all-pessimistic corner {ref}")
    if modes[ref] != part["arms"]:
        raise ValueError(f"arms must equal modes.{ref}")


def execute_claim(claim: Claim, *, runs_dir: Path, deadline: datetime,
                  deps: RunnerDeps, catalog_version: str,
                  require_clean: bool = True) -> dict[str, Any]:
    """Run both arms for a claim, persist and return the runner-result body.

    Primaries run on this clean origin/main checkout; replications run in a worktree
    pinned at the primary's engine_ref (``deps.pinned_arms``) so both phases use the
    same engine code. ``require_clean=False`` is only for the local ``--dry-run``."""
    t0 = time.monotonic()
    if claim.phase == "replication" and require_clean:
        claim_pin(claim)  # the engine pin is checked before anything else
    if claim.account_equity is None:
        eq, note = resolve_account_equity(
            claim, pin_dir=deps.equity_pin_dir(), now=deps.now(),
            is_trading_day=deps.is_trading_day,
            fetch=lambda: deps.fetch_equity(deps.now(), deps.is_trading_day))
        claim = dataclasses.replace(claim, account_equity=eq, equity_note=note)
    if claim.phase == "replication" and require_clean:
        part = deps.pinned_arms(claim, runs_dir, deadline)
    elif claim.phase == "forward":
        part = _forward_part(claim, runs_dir, deadline, deps)
    else:
        part = compute_arms(claim, runs_dir=runs_dir, deadline=deadline, deps=deps,
                            catalog_version=catalog_version, require_clean=require_clean)
    missing = [k for k in PART_KEYS if k not in part]
    if missing:
        raise ValueError(f"arm result missing {missing}")
    check_modes(part)
    body = {"claim_id": claim.claim_id, "phase": claim.phase,
            **{k: part[k] for k in PART_KEYS + OPTIONAL_PART_KEYS if k in part},
            "runtime_seconds": round(time.monotonic() - t0, 1), "label": LABEL}
    expires = claim.expires_at or (deps.now() + timedelta(hours=CLAIM_TTL_HOURS))
    _write_json(result_path(runs_dir, claim, PENDING), {
        "experiment_id": claim.experiment_id, "phase": claim.phase,
        "claim_expires_at": expires.isoformat(), "body": body})
    return body


# ---------------------------------------------------------------------------
# Forward confirmation (contract v1.7): new bars, current engine, old vs promoted values
# ---------------------------------------------------------------------------


class ForwardDataUnavailable(ReasonedFailure):
    """The forward bar cache could not be prepared (download failed / incomplete)."""
    reason = "forward_data_unavailable"


FORWARD_CREDENTIAL_ENVS = ("ALPACA_KEY_ID", "ALPACA_SECRET_KEY")


def _default_forward_dir() -> Path:
    from backtest.forward_data import default_forward_dir  # noqa: PLC0415
    return default_forward_dir()


def forward_capable() -> bool:
    """True when this runner can download forward bars (market-data credentials set). A
    runner that cannot must not list "forward" in its claim (it would burn attempts)."""
    return all(os.environ.get(k, "").strip() for k in FORWARD_CREDENTIAL_ENVS)


def _research_root() -> Path:
    from backtest.cache import DATA_ROOT  # noqa: PLC0415
    return DATA_ROOT


def _forward_part(claim: Claim, runs_dir: Path, deadline: datetime,
                  deps: RunnerDeps) -> dict[str, Any]:
    from backtest.forward_data import ForwardDataError, ensure_separate  # noqa: PLC0415
    fdir = deps.forward_data_dir()
    try:
        ensure_separate(fdir, _research_root())
        info = deps.forward_download(claim, fdir, deadline)
    except ForwardDataError as exc:
        raise ForwardDataUnavailable(str(exc), window_end=claim.end.isoformat()) from exc
    if not info.get("ok"):
        raise ForwardDataUnavailable(str(info.get("error") or "forward download failed"),
                                     window_end=claim.end.isoformat())
    part = deps.forward_arms(claim, runs_dir, deadline, fdir)
    notes = list(part.get("notes") or [])
    notes.append(f"forward window {claim.start}..{claim.end}: bars from FORWARD_DATA_DIR "
                 f"(data digest {str(info.get('data_digest'))[:16]}), never backtest_data/; "
                 "current engine (clean origin/main)")
    notes.append("forward universe: asset list seeded from the research cache (symbols "
                 "listed since are absent); candidates built by the same point-in-time code")
    part["notes"] = notes
    return part


def _child_budget(deadline: datetime) -> float:
    return max(60.0, (deadline - datetime.now(deadline.tzinfo)).total_seconds() + 120)


def run_forward_download(claim: Claim, fdir: Path, deadline: datetime, *,
                         python: str | None = None) -> dict[str, Any]:
    """``python -m backtest.cli forward-download`` with BACKTEST_DATA_DIR = the forward
    root (the downloader binds its paths at import, so it must be a fresh process)."""
    import sys  # noqa: PLC0415
    work = fdir / ".runs"
    work.mkdir(parents=True, exist_ok=True)
    out = work / f"download-{claim.experiment_id}-{claim.end.isoformat()}.json"
    out.unlink(missing_ok=True)
    env = {**os.environ, "BACKTEST_DATA_DIR": str(fdir.resolve()),
           "FORWARD_RESEARCH_DATA_DIR": str(_research_root().resolve())}
    cmd = [python or sys.executable, "-m", "backtest.cli", "forward-download",
           "--start", claim.start.isoformat(), "--end", claim.end.isoformat(),
           "--out", str(out)]
    try:
        proc = subprocess.run(cmd, cwd=REPO_ROOT, env=env, timeout=_child_budget(deadline),
                              check=False)
    except subprocess.TimeoutExpired as exc:
        raise DeadlineExceeded("forward download exceeded the deadline") from exc
    result: dict[str, Any] = json.loads(out.read_text()) if out.exists() else {}
    if proc.returncode != 0 or not result.get("ok"):
        return {"ok": False, "error": str(result.get("error") or f"rc={proc.returncode}")[:1500]}
    return result


def run_forward_arms(claim: Claim, runs_dir: Path, deadline: datetime, fdir: Path, *,
                     python: str | None = None) -> dict[str, Any]:
    """Both arms with the CURRENT engine (this clean origin/main checkout) over the
    forward cache: ``python -m backtest.cli experiment-arm`` in REPO_ROOT with
    BACKTEST_DATA_DIR = the forward root (engine_digest then covers the forward data)."""
    import sys  # noqa: PLC0415
    sha = pinned_engine_ref()
    work = runs_dir / claim.experiment_id / phase_dir(claim)
    work.mkdir(parents=True, exist_ok=True)
    req, out = work / ARM_REQUEST, work / ARM_RESULT
    out.unlink(missing_ok=True)
    _write_json(req, _claim_request(claim, runs_dir, deadline, sha))
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT), "BACKTEST_DATA_DIR": str(fdir.resolve()),
           "BACKTEST_RUNS_DIR": str(runs_dir.resolve())}
    cmd = [python or sys.executable, "-m", "backtest.cli", "experiment-arm",
           "--request", str(req.resolve()), "--out", str(out.resolve())]
    try:
        proc = subprocess.run(cmd, cwd=REPO_ROOT, env=env, timeout=_child_budget(deadline),
                              check=False)
    except subprocess.TimeoutExpired as exc:
        raise DeadlineExceeded("forward arm run exceeded the deadline") from exc
    result: dict[str, Any] = json.loads(out.read_text()) if out.exists() else {}
    if proc.returncode != 0 or not result.get("ok"):
        raise RuntimeError(f"forward arm run failed (rc={proc.returncode}): "
                           f"{str(result.get('error'))[:1500]}")
    return result


# ---------------------------------------------------------------------------
# Replications: run the primary's engine from a pinned worktree
# ---------------------------------------------------------------------------

STATE_DIR = Path(os.environ.get("EXPERIMENT_STATE_DIR",
                                str(Path.home() / ".altoguarda" / "experiment-runner")))
PINNED_MAX_AGE_DAYS = 30
ARM_REQUEST = "arm-request.json"
ARM_RESULT = "arm-result.json"


class PinError(Exception):
    """The replication's pinned engine cannot be used (missing, unknown, not on main)."""


@dataclass(frozen=True)
class Pin:
    engine_ref: str
    engine_digest: str | None
    baseline_digest: str | None


def claim_pin(claim: Claim) -> Pin:
    """The primary's engine pin from a replication claim: ``pinned`` (alt-agi v1.4
    claim) or ``experiment.evaluation_plan.primary_engine_*`` as a fallback."""
    raw = claim.raw

    def obj(v: Any) -> dict[str, Any]:
        return v if isinstance(v, dict) else {}

    pinned = obj(raw.get("pinned"))
    plan = obj(obj(raw.get("experiment") or raw).get("evaluation_plan"))
    ref = pinned.get("engine_ref") or plan.get("primary_engine_ref")
    if not isinstance(ref, str) or not _SHA40.match(ref):
        raise PinError(f"replication claim has no clean pinned engine_ref ({ref!r})")
    return Pin(ref, pinned.get("engine_digest") or plan.get("primary_engine_digest"),
               pinned.get("baseline_digest") or plan.get("baseline_digest"))


def _is_ancestor_of_main(repo: Path, sha: str) -> bool:
    try:
        r = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", sha,
                            "refs/remotes/origin/main"], capture_output=True, text=True,
                           timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise PinError(f"cannot check ancestry of {sha[:12]}: {exc}") from exc
    if r.returncode not in (0, 1):
        raise PinError(f"unknown engine_ref {sha[:12]}: {r.stderr.strip()[:200]}")
    return r.returncode == 0


def _tree_at(tree: Path, sha: str) -> bool:
    try:
        return (_git(tree, "rev-parse", "HEAD").strip() == sha
                and not _git(tree, "status", "--porcelain").strip())
    except (OSError, subprocess.SubprocessError):
        return False


def ensure_pinned_worktree(sha: str, *, repo: Path = REPO_ROOT,
                           state_dir: Path | None = None) -> Path:
    """Create or reuse ``<state>/pinned/<sha>``: a clean detached worktree at ``sha``
    that is an ancestor of origin/main. Raises PinError otherwise."""
    if not _SHA40.match(sha):
        raise PinError(f"engine_ref {sha!r} is not a 40-hex sha")
    if not _is_ancestor_of_main(repo, sha):
        raise PinError(f"engine_ref {sha[:12]} is not an ancestor of origin/main")
    root = (state_dir or STATE_DIR) / "pinned"
    tree = root / sha
    try:
        if (tree / ".git").exists():
            if not _tree_at(tree, sha):
                _git(tree, "checkout", "--quiet", "--force", "--detach", sha)
                _git(tree, "clean", "-fdxq")
        else:
            root.mkdir(parents=True, exist_ok=True)
            _git(repo, "worktree", "prune")
            _git(repo, "worktree", "add", "--quiet", "--detach", str(tree), sha)
    except (OSError, subprocess.SubprocessError) as exc:
        raise PinError(f"cannot prepare pinned worktree for {sha[:12]}: {exc}") from exc
    if not _tree_at(tree, sha):
        raise PinError(f"pinned worktree {tree} is not clean at {sha[:12]}")
    (root / f"{sha}.last-used").touch()
    return tree


def prune_pinned_worktrees(*, now: float | None = None, repo: Path = REPO_ROOT,
                           state_dir: Path | None = None, keep: frozenset[str] = frozenset(),
                           max_age_days: int = PINNED_MAX_AGE_DAYS) -> list[str]:
    """Remove pinned worktrees not used for ``max_age_days``. Returns removed shas."""
    root = (state_dir or STATE_DIR) / "pinned"
    if not root.is_dir():
        return []
    cutoff = (now if now is not None else time.time()) - max_age_days * 86400
    removed: list[str] = []
    for tree in sorted(root.iterdir()):
        sha = tree.name
        if not (tree.is_dir() and _SHA40.match(sha)) or sha in keep:
            continue
        marker = root / f"{sha}.last-used"
        last = (marker if marker.exists() else tree).stat().st_mtime
        if last >= cutoff:
            continue
        try:
            _git(repo, "worktree", "remove", "--force", str(tree))
        except (OSError, subprocess.SubprocessError):
            import shutil  # noqa: PLC0415
            shutil.rmtree(tree, ignore_errors=True)
            try:
                _git(repo, "worktree", "prune")
            except (OSError, subprocess.SubprocessError):
                pass
        marker.unlink(missing_ok=True)
        removed.append(sha)
        logger.info("pruned pinned worktree %s", sha[:12])
    return removed


def _claim_request(claim: Claim, runs_dir: Path, deadline: datetime, sha: str) -> dict[str, Any]:
    return {"experiment_id": claim.experiment_id, "claim_id": claim.claim_id,
            "phase": claim.phase, "start": claim.start.isoformat(),
            "end": claim.end.isoformat(), "in_sample_end": claim.in_sample_end.isoformat(),
            "oos_start": claim.oos_start.isoformat(), "overrides": claim.overrides,
            "catalog_version": claim.catalog_version, "deadline": deadline.isoformat(),
            "runs_dir": str(runs_dir.resolve()), "engine_ref": sha,
            "account_equity": (None if claim.account_equity is None
                               else str(claim.account_equity)),
            "equity_note": claim.equity_note,
            "baseline_overrides": claim.baseline_overrides,
            "playbook": claim.playbook}


def run_pinned_arms(claim: Claim, runs_dir: Path, deadline: datetime, *,
                    repo: Path = REPO_ROOT, state_dir: Path | None = None,
                    python: str | None = None) -> dict[str, Any]:
    """Run both arms with the primary's engine: ``python -m backtest.cli experiment-arm``
    inside ``<state>/pinned/<engine_ref>`` (that tree's code computes runs, metrics and
    engine_digest). This process only prepares the tree and reads the JSON result."""
    import sys  # noqa: PLC0415
    pin = claim_pin(claim)
    tree = ensure_pinned_worktree(pin.engine_ref, repo=repo, state_dir=state_dir)
    prune_pinned_worktrees(repo=repo, state_dir=state_dir, keep=frozenset({pin.engine_ref}))
    work = runs_dir / claim.experiment_id / phase_dir(claim)
    work.mkdir(parents=True, exist_ok=True)
    req, out = work / ARM_REQUEST, work / ARM_RESULT
    out.unlink(missing_ok=True)
    _write_json(req, _claim_request(claim, runs_dir, deadline, pin.engine_ref))
    from backtest.cache import DATA_ROOT  # noqa: PLC0415
    env = {**os.environ, "PYTHONPATH": str(tree), "BACKTEST_DATA_DIR": str(DATA_ROOT.resolve()),
           "BACKTEST_RUNS_DIR": str(runs_dir.resolve())}
    budget = _child_budget(deadline)
    cmd = [python or sys.executable, "-m", "backtest.cli", "experiment-arm",
           "--request", str(req.resolve()), "--out", str(out.resolve())]
    try:
        proc = subprocess.run(cmd, cwd=tree, env=env, timeout=budget, check=False)
    except subprocess.TimeoutExpired as exc:
        raise DeadlineExceeded(f"pinned arm run exceeded {budget:.0f}s") from exc
    result: dict[str, Any] = json.loads(out.read_text()) if out.exists() else {}
    if proc.returncode != 0 or not result.get("ok"):
        raise RuntimeError(f"pinned engine {pin.engine_ref[:12]} arm run failed "
                           f"(rc={proc.returncode}): {str(result.get('error'))[:1500]}")
    notes = list(result.get("notes") or [])
    notes.append(f"replication ran the primary's engine {pin.engine_ref} (pinned worktree)")
    if pin.engine_digest and result.get("engine_digest") != pin.engine_digest:
        notes.append("engine_digest differs from the primary's although the code is pinned "
                     "(environment or data drift)")
    if pin.baseline_digest and result.get("baseline_digest") != pin.baseline_digest:
        notes.append("baseline_digest differs from the primary's")
    result["notes"] = notes
    return result


def run_arm_request(request: Path, out: Path, deps: RunnerDeps | None = None) -> int:
    """``experiment-arm`` entry point, executed inside a pinned worktree: verifies this
    process imports the pinned tree's code at the requested sha, runs ``compute_arms``
    and writes ``{"ok": true, ...part}`` or ``{"ok": false, "error"}`` to ``out``."""
    try:
        req = json.loads(request.read_text())
        sha = str(req["engine_ref"])
        if Path.cwd().resolve() != REPO_ROOT:
            raise UncleanCheckout(f"imported backtest from {REPO_ROOT}, not the pinned tree "
                                  f"{Path.cwd().resolve()}")
        if not (_SHA40.match(sha) and _tree_at(REPO_ROOT, sha)):
            raise UncleanCheckout(f"pinned tree {REPO_ROOT} is not clean at {sha[:12]}")
        claim = Claim(experiment_id=str(req["experiment_id"]), claim_id=str(req["claim_id"]),
                      phase=str(req["phase"]), start=_d(req["start"], "start"),
                      end=_d(req["end"], "end"),
                      in_sample_end=_d(req["in_sample_end"], "in_sample_end"),
                      oos_start=_d(req["oos_start"], "oos_start"),
                      overrides=dict(req["overrides"]),
                      catalog_version=req.get("catalog_version"),
                      account_equity=(Decimal(str(req["account_equity"]))
                                      if req.get("account_equity") else None),
                      equity_note=str(req.get("equity_note") or ""),
                      baseline_overrides=(dict(req["baseline_overrides"])
                                          if req.get("baseline_overrides") is not None
                                          else None),
                      playbook=(dict(req["playbook"]) if req.get("playbook") else None))
        deps = dataclasses.replace(deps or RunnerDeps(), engine_ref=lambda: sha)
        part = compute_arms(claim, runs_dir=Path(req["runs_dir"]),
                            deadline=datetime.fromisoformat(req["deadline"]), deps=deps,
                            catalog_version=build_catalog(engine_ref=sha)["catalog_version"])
    except Exception as exc:  # noqa: BLE001 — reported to the parent runner
        logger.exception("pinned arm run failed")
        _write_json(out, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        return 1
    _write_json(out, {"ok": True, **part})
    return 0


# ---------------------------------------------------------------------------
# Persisted results: post, and re-post after an alt-agi outage
# ---------------------------------------------------------------------------

CLAIM_TTL_HOURS = 24  # contract: claims expire after 24h (used if the claim omits it)
PENDING = "runner-result.pending.json"
POSTED = "runner-result.json"
REJECTED = "runner-result.rejected.json"
EXPIRED = "runner-result.expired.json"


def result_path(runs_dir: Path, claim: Claim, name: str) -> Path:
    return runs_dir / claim.experiment_id / phase_dir(claim) / name


def post_persisted(client: AltAgiClient, pending: Path) -> None:
    """POST one persisted result; on success rename it to runner-result.json, on a
    definitive rejection (4xx other than 408/429) to .rejected.json. Transient errors
    (network, timeout, 5xx, 408, 429) propagate and the file stays pending."""
    env = json.loads(pending.read_text())
    try:
        client.post_result(str(env["experiment_id"]), env["body"])
    except AltAgiHTTPError as exc:
        if exc.definitive:
            os.replace(pending, pending.with_name(REJECTED))
        raise
    os.replace(pending, pending.with_name(POSTED))


def repost_pending(client: AltAgiClient, runs_dir: Path, now: datetime) -> int:
    """Re-post results persisted while alt-agi was unreachable (unexpired claims only).

    Returns how many were posted. Raises (httpx.TransportError, or AltAgiHTTPError with
    a transient status) if alt-agi is still unreachable or overloaded — the caller must
    not claim new work then.
    """
    posted = 0
    for pending in sorted(runs_dir.glob(f"*/*/{PENDING}")):
        try:
            env = json.loads(pending.read_text())
            exp_id, phase = str(env["experiment_id"]), str(env["phase"])
            expires = datetime.fromisoformat(str(env["claim_expires_at"]))
            if not (SAFE_ID.match(exp_id) and phase in PHASES and expires.tzinfo):
                raise ValueError("bad pending envelope")
        except (OSError, KeyError, TypeError, ValueError) as exc:
            logger.error("unreadable pending result %s: %s", pending, exc)
            os.replace(pending, pending.with_name(REJECTED))
            continue
        if expires <= now:
            logger.warning("claim for %s/%s expired before its result was posted", exp_id,
                           phase)
            os.replace(pending, pending.with_name(EXPIRED))
            continue
        try:
            post_persisted(client, pending)
        except AltAgiHTTPError as exc:
            if not exc.definitive:
                raise
            logger.error("persisted result for %s/%s rejected: %s", exp_id, phase, exc)
            continue
        logger.info("re-posted persisted result for %s/%s", exp_id, phase)
        posted += 1
    return posted


def claim_phases(requested: Sequence[str] | None = None,
                 capable: Callable[[], bool] = forward_capable) -> list[str]:
    """Phases this runner lists in its claim (v1.7): every phase it implements, minus
    "forward" when it cannot download forward bars (no market-data credentials)."""
    phases = [p for p in (requested or PHASES) if p in PHASES]
    if "forward" in phases and not capable():
        logger.warning("forward runs need %s; not claiming forward windows",
                       "/".join(FORWARD_CREDENTIAL_ENVS))
        phases.remove("forward")
    return phases


def run_once(client: AltAgiClient, *, runs_dir: Path, deadline: datetime,
             deps: RunnerDeps | None = None,
             phases: Sequence[str] | None = None) -> int:
    """Re-post persisted results, publish catalog, claim one experiment and run it.

    ``phases``: the claim body's phases (v1.7; default every phase this runner can run,
    see ``claim_phases``). Nothing claimable for them → RC_IDLE.

    Returns 0 experiment run and posted, 1 the claimed experiment failed (reported) or
    alt-agi became unreachable, 2 refused (live hours, < MIN_RUN_MINUTES before the
    deadline, the engine checkout is not clean at origin/main, or alt-agi unreachable
    with results still pending), RC_IDLE nothing queued (204).
    """
    deps = deps or RunnerDeps()
    now = deps.now()
    if in_quiet_hours(now, deps.is_trading_day):
        logger.error("refusing to run during 07:30-16:15 ET on a trading day")
        return 2
    if too_close_to_deadline(now, deadline):
        logger.error("refusing to start: less than %d minutes before the deadline %s",
                     MIN_RUN_MINUTES, deadline.isoformat())
        return 2
    try:
        ref = deps.engine_ref()
    except UncleanCheckout as exc:
        logger.error("refusing to benchmark: %s", exc)
        return 2
    try:
        repost_pending(client, runs_dir, now)
    except (httpx.TransportError, AltAgiHTTPError) as exc:
        logger.error("alt-agi unreachable with pending results; not claiming: %s", exc)
        return 2
    wanted = list(phases) if phases is not None else claim_phases()
    if not wanted:
        logger.info("no claimable phases")
        return RC_IDLE
    catalog = build_catalog(engine_ref=ref)
    client.put_catalog(catalog)
    payload = client.claim(wanted)
    if payload is None:
        logger.info("nothing to claim for phases %s", wanted)
        return RC_IDLE
    exp_id, claim_id = claim_ids(payload)
    try:
        claim = parse_claim(payload)
        if claim.phase not in wanted:
            raise ClaimError(f"alt-agi handed out a {claim.phase} claim; this runner asked "
                             f"for {wanted}")
        logger.info("claimed %s phase=%s window=%s..%s overrides=%s%s", claim.experiment_id,
                    claim.phase, claim.start, claim.end, sorted(claim.overrides),
                    f" playbook={json.dumps(claim.playbook, sort_keys=True)}"
                    if claim.playbook else "")
        execute_claim(claim, runs_dir=runs_dir, deadline=deadline, deps=deps,
                      catalog_version=catalog["catalog_version"])
    except Exception as exc:  # noqa: BLE001 — every failure is reported to alt-agi
        logger.exception("experiment %s failed", exp_id)
        text = (exc.failure_text() if isinstance(exc, ReasonedFailure)
                else f"{type(exc).__name__}: {exc}")
        _report_failure(client, exp_id, claim_id, text)
        return 1
    try:
        post_persisted(client, result_path(runs_dir, claim, PENDING))
    except Exception as exc:  # noqa: BLE001 — classified below
        if is_transient(exc):
            logger.error("alt-agi unavailable; result for %s kept pending for re-post: %s",
                         claim.experiment_id, exc)
            return 1
        # definitive 4xx (file already renamed .rejected) or a local error → runner-failure
        logger.exception("result for %s rejected", claim.experiment_id)
        _report_failure(client, exp_id, claim_id, f"result rejected: {exc}")
        return 1
    logger.info("posted result for %s", claim.experiment_id)
    return 0


def _report_failure(client: AltAgiClient, exp_id: str | None, claim_id: str | None,
                    error: str) -> None:
    if not (exp_id and claim_id):
        logger.error("claim without experiment_id/claim_id; cannot post runner-failure")
        return
    try:
        client.post_failure(exp_id, claim_id, error)
    except Exception:  # noqa: BLE001
        logger.exception("could not post runner-failure for %s", exp_id)
