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
Results are BAR_MODELED. Never writes BACKTEST_DATA_DIR; runs go under
BACKTEST_RUNS_DIR (default backtest_runs/experiments/).
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import math
import os
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from datetime import time as dtime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

from backtest.config import RunConfig, config_hash
from backtest.engine_digest import engine_digest as compute_engine_digest
from backtest.experiment_catalog import build_catalog, build_run_config, validate_overrides

logger = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")
LABEL = "BAR_MODELED"
TOKEN_ENV = "ALT_AGI_EXPERIMENT_RUNNER_TOKEN"
PROFIT_FACTOR_CAP = 1000.0
QUIET_START = dtime(7, 30)
QUIET_END = dtime(16, 15)
REPO_ROOT = Path(__file__).resolve().parents[1]
RC_IDLE = 3  # run_once: nothing queued (204); the CLI exits 0
MIN_RUN_MINUTES = 30  # refuse to start with less time than this before the deadline
PHASES = ("primary", "replication")
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")

Engine = Callable[..., list[Any]]
CandidateFn = Callable[[date, Any], list[Any]]


class DeadlineExceeded(Exception):
    """The run hit its hard deadline (default 07:00 ET) and was aborted."""


class ClaimError(Exception):
    """The claim response could not be interpreted."""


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

    def claim(self) -> dict[str, Any] | None:
        resp = self._req("POST", "/v1/experiments/claim", {})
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
        raw=payload,
    )


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


def _finite(x: float, cap: float | None = None) -> float:
    if math.isnan(x):
        return 0.0
    if math.isinf(x):
        return (cap if cap is not None else 0.0) * (1 if x > 0 else -1)
    return float(x)


def segment_metrics(day_results: list[Any], start: date | None = None,
                    end: date | None = None) -> dict[str, float | int]:
    """Contract metric block M for the days in [start, end] (ISO-date inclusive).

    Equity metrics start from the segment's first-day equity, so in-sample and
    out-of-sample are each measured as their own run of the same equity curve.
    """
    from backtest.metrics import compute_metrics  # noqa: PLC0415
    lo = start.isoformat() if start else ""
    hi = end.isoformat() if end else "9999"
    days = [dr for dr in day_results if lo <= str(dr.date)[:10] <= hi]
    rs: list[float] = [r for dr in days for r in _trade_rs(dr)]
    n = len(rs)
    mean_r = sum(rs) / n if n else 0.0
    std_r = math.sqrt(sum((r - mean_r) ** 2 for r in rs) / (n - 1)) if n > 1 else 0.0
    if not days:
        m = None
    else:
        m = compute_metrics(days, Decimal(str(days[0].equity_start)))
    return {
        "n_trades": n,
        "mean_r": _finite(mean_r),
        "std_r": _finite(std_r),
        "hit_ratio": _finite(m.hit_ratio) if m else 0.0,
        "expectancy_r": _finite(m.expectancy_r) if m else 0.0,
        "profit_factor": _finite(m.profit_factor, PROFIT_FACTOR_CAP) if m and n else 0.0,
        "sharpe": _finite(m.sharpe) if m else 0.0,
        "max_drawdown": _finite(m.max_drawdown) if m else 0.0,
        "total_return": _finite(m.total_return) if m else 0.0,
    }


def _trade_rs(day: Any) -> list[float]:
    rs: list[float] = []
    for t in day.trades:
        try:
            rs.append(float(t.r_multiple))
        except (TypeError, ValueError):
            pass
    return rs


def daily_series(day_results: list[Any], start: date, end: date,
                 is_trading_day: Callable[[date], bool]) -> list[dict[str, Any]]:
    """[{date, sum_r, n}] for EVERY trading day in [start, end] (contract v1.3).

    Days the engine did not report (no candidates / no data) are zero-trade days, so
    both arms of a claim always carry the identical date list. Uses the same R values
    as ``segment_metrics`` (sum of n == n_trades, sum of sum_r == n_trades * mean_r).
    """
    by_date: dict[str, list[float]] = {}
    for dr in day_results:
        key = str(dr.date)[:10]
        if start.isoformat() <= key <= end.isoformat():
            by_date.setdefault(key, []).extend(_trade_rs(dr))
    out: list[dict[str, Any]] = []
    d = start
    while d <= end:
        if is_trading_day(d):
            rs = by_date.pop(d.isoformat(), [])
            out.append({"date": d.isoformat(), "sum_r": _finite(math.fsum(rs)), "n": len(rs)})
        d += timedelta(days=1)
    stray = sorted(k for k, rs in by_date.items() if rs)
    if stray:
        raise ValueError(f"engine reported trades on non-trading days {stray[:5]}")
    return out


def arm_metrics(day_results: list[Any], claim: Claim,
                is_trading_day: Callable[[date], bool] | None = None,
                ) -> dict[str, dict[str, Any]]:
    """Per-segment metric blocks M (+ ``daily`` when a trading-day calendar is given)."""
    segs = {"full": (claim.start, claim.end),
            "in_sample": (claim.start, claim.in_sample_end),
            "out_of_sample": (claim.oos_start, claim.end)}
    out: dict[str, dict[str, Any]] = {}
    for name, (lo, hi) in segs.items():
        block: dict[str, Any] = dict(segment_metrics(day_results, lo, hi))
        if is_trading_day is not None:
            block["daily"] = daily_series(day_results, lo, hi, is_trading_day)
        out[name] = block
    return out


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
    """sha256 of BACKTEST_DATA_DIR/manifest.json (None when absent → no caching)."""
    if data_root is None:
        from backtest.cache import DATA_ROOT  # noqa: PLC0415
        data_root = DATA_ROOT
    p = data_root / "manifest.json"
    if not p.exists():
        return None
    return hashlib.sha256(p.read_bytes()).hexdigest()


def baseline_digest(cfg: RunConfig) -> str:
    """sha256 of the baseline's effective StrategyParams (contract v1.3), independent of
    the run window / name so primary and replication share it."""
    blob = json.dumps(dataclasses.asdict(cfg.params), sort_keys=True, default=str,
                      separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()


def baseline_cache_key(cfg: RunConfig, engine_digest: str) -> str:
    """Contract v1.4: (engine_digest, baseline_digest, window). The engine digest already
    covers the code, environment and data manifest; engine_ref is deliberately absent so
    an unrelated commit on main does not invalidate the cache."""
    blob = json.dumps({"engine_digest": engine_digest, "baseline_digest": baseline_digest(cfg),
                       "start": cfg.start.isoformat(), "end": cfg.end.isoformat()},
                      sort_keys=True)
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


def too_close_to_deadline(now: datetime, deadline: datetime) -> bool:
    return deadline - now < timedelta(minutes=MIN_RUN_MINUTES)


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


def run_arm(config: RunConfig, out_dir: Path, *, engine: Engine, base_candidates: CandidateFn,
            deadline: datetime, now: Callable[[], datetime],
            minute_symbols: Callable[[date], set[str] | None] | None,
            is_trading_day: Callable[[date], bool] = _is_trading_day,
            ) -> tuple[list[Any], ArmStats]:
    stats = ArmStats()

    def candidate_fn(d: date, params: Any) -> list[Any]:
        t = now()
        if t >= deadline:
            raise DeadlineExceeded(f"deadline {deadline.isoformat()} reached at {d}")
        if in_quiet_hours(t, is_trading_day):
            raise DeadlineExceeded(f"live hours reached at {t.isoformat()} (sim day {d})")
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
    is_trading_day: Callable[[date], bool] = _is_trading_day


def execute_claim(claim: Claim, *, runs_dir: Path, deadline: datetime,
                  deps: RunnerDeps, catalog_version: str,
                  require_clean: bool = True) -> dict[str, Any]:
    """Run both arms for a claim and return the runner-result body.

    ``require_clean=False`` is only for the local ``--dry-run`` (never posted)."""
    t0 = time.monotonic()
    if claim.catalog_version and claim.catalog_version != catalog_version:
        raise ValueError(f"catalog_version mismatch: claim {claim.catalog_version[:12]} vs "
                         f"runner {catalog_version[:12]}")
    _, errors = validate_overrides(claim.overrides)
    if errors:
        raise ValueError("overrides rejected by runner catalog: " + "; ".join(errors))
    base_cfg = build_run_config(None, claim.start, claim.end, "experiment-baseline")
    var_cfg = build_run_config(claim.overrides, claim.start, claim.end, "experiment-variant")
    ref = deps.engine_ref()
    if require_clean and not _SHA40.match(ref):
        raise UncleanCheckout(f"engine_ref {ref!r} is not a clean 40-hex git sha")
    digest = deps.data_digest()
    edigest = deps.engine_digest(digest)
    if not _SHA64.match(edigest):
        raise ValueError(f"engine_digest {edigest!r} is not 64 hex")
    notes: list[str] = []

    # baseline (cached by engine_digest + baseline_digest + window)
    cacheable = digest is not None and bool(_SHA40.match(ref))
    key = baseline_cache_key(base_cfg, edigest)
    bdir = runs_dir / "baselines" / key[:24]
    cache_file = bdir / "days.json"
    if cacheable and cache_file.exists():
        base_days = _load_days(json.loads(cache_file.read_text()))
        base_stats = ArmStats(cache_hit=True)
        meta = json.loads((bdir / "meta.json").read_text()) if (bdir / "meta.json").exists() \
            else {}
        base_stats.candidates = int(meta.get("candidates", 0))
        base_stats.missing_minute_bars = int(meta.get("missing_minute_bars", 0))
        notes.append(f"baseline cache hit {key[:12]}")
    else:
        if not cacheable:
            notes.append("baseline not cached (no data manifest or unpinned engine)")
        base_days, base_stats = run_arm(
            base_cfg, bdir if cacheable else runs_dir / claim.experiment_id / claim.phase
            / "baseline", engine=deps.engine, base_candidates=deps.base_candidates,
            deadline=deadline, now=deps.now, minute_symbols=deps.minute_symbols,
            is_trading_day=deps.is_trading_day)
        if cacheable:
            _write_json(bdir / "meta.json", {
                "config_hash": config_hash(base_cfg), "start": claim.start.isoformat(),
                "end": claim.end.isoformat(), "engine_digest": edigest,
                "baseline_digest": baseline_digest(base_cfg), "engine_ref": ref,
                "data_manifest": digest,
                "candidates": base_stats.candidates,
                "missing_minute_bars": base_stats.missing_minute_bars, "label": LABEL})
            _write_json(cache_file, _dump_days(base_days))

    vdir = runs_dir / claim.experiment_id / claim.phase / "variant"
    var_days, var_stats = run_arm(
        var_cfg, vdir, engine=deps.engine, base_candidates=deps.base_candidates,
        deadline=deadline, now=deps.now, minute_symbols=deps.minute_symbols,
            is_trading_day=deps.is_trading_day)

    for name, st in (("baseline", base_stats), ("variant", var_stats)):
        if st.missing_minute_bars:
            notes.append(f"{name}: {st.missing_minute_bars}/{st.candidates} candidates had no "
                         "cached minute bars (recorded as NO_TRIGGER)")
    notes.append("production_confirm_limit entries are modelled as stop entries at the OR "
                 "boundary; rs/range filters, sector cap, VIX/alt-agi regime, macro blackout "
                 "and SPY<SMA200 haircut are not modelled (see catalog not_backtestable)")
    notes.append("data: Alpaca SIP bars (live RVOL is IEX)")
    body = {
        "claim_id": claim.claim_id,
        "phase": claim.phase,
        "engine_ref": ref,
        "engine_digest": edigest,
        "catalog_version": catalog_version,
        "baseline_config_hash": config_hash(base_cfg),
        "variant_config_hash": config_hash(var_cfg),
        "baseline_digest": baseline_digest(base_cfg),
        "arms": {"baseline": arm_metrics(base_days, claim, deps.is_trading_day),
                 "variant": arm_metrics(var_days, claim, deps.is_trading_day)},
        "runtime_seconds": round(time.monotonic() - t0, 1),
        "label": LABEL,
        "notes": notes,
    }
    expires = claim.expires_at or (deps.now() + timedelta(hours=CLAIM_TTL_HOURS))
    _write_json(result_path(runs_dir, claim, PENDING), {
        "experiment_id": claim.experiment_id, "phase": claim.phase,
        "claim_expires_at": expires.isoformat(), "body": body})
    return body


# ---------------------------------------------------------------------------
# Persisted results: post, and re-post after an alt-agi outage
# ---------------------------------------------------------------------------

CLAIM_TTL_HOURS = 24  # contract: claims expire after 24h (used if the claim omits it)
PENDING = "runner-result.pending.json"
POSTED = "runner-result.json"
REJECTED = "runner-result.rejected.json"
EXPIRED = "runner-result.expired.json"


def result_path(runs_dir: Path, claim: Claim, name: str) -> Path:
    return runs_dir / claim.experiment_id / claim.phase / name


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


def run_once(client: AltAgiClient, *, runs_dir: Path, deadline: datetime,
             deps: RunnerDeps | None = None) -> int:
    """Re-post persisted results, publish catalog, claim one experiment and run it.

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
    catalog = build_catalog(engine_ref=ref)
    client.put_catalog(catalog)
    payload = client.claim()
    if payload is None:
        logger.info("no queued experiments")
        return RC_IDLE
    exp_id, claim_id = claim_ids(payload)
    try:
        claim = parse_claim(payload)
        logger.info("claimed %s phase=%s window=%s..%s overrides=%s", claim.experiment_id,
                    claim.phase, claim.start, claim.end, sorted(claim.overrides))
        execute_claim(claim, runs_dir=runs_dir, deadline=deadline, deps=deps,
                      catalog_version=catalog["catalog_version"])
    except Exception as exc:  # noqa: BLE001 — every failure is reported to alt-agi
        logger.exception("experiment %s failed", exp_id)
        _report_failure(client, exp_id, claim_id, f"{type(exc).__name__}: {exc}")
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
