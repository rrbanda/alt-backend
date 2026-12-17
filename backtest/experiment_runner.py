"""Experiment runner — the alt-backend side of the alt-agi experiment loop.

Flow per invocation (contract /tmp/experiment-loop-contract.md v1 + v1.1):
  publish catalog → claim (204 → nothing to do) → baseline + variant backtests over the
  claimed window (primary or replication) → per-arm metrics for full / in-sample /
  out-of-sample → POST runner-result. Any exception or the hard deadline → POST
  runner-failure (alt-agi requeues by attempts).

The runner never decides a verdict; alt-agi computes p-values, deltas and verdicts.
Results are BAR_MODELED. Never writes BACKTEST_DATA_DIR; runs go under
BACKTEST_RUNS_DIR (default backtest_runs/experiments/).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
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
from zoneinfo import ZoneInfo

import httpx

from backtest.config import RunConfig, config_hash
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

Engine = Callable[..., list[Any]]
CandidateFn = Callable[[date, Any], list[Any]]


class DeadlineExceeded(Exception):
    """The run hit its hard deadline (default 07:00 ET) and was aborted."""


class ClaimError(Exception):
    """The claim response could not be interpreted."""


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
            raise RuntimeError(
                f"alt-agi {method} {path} → HTTP {resp.status_code}: {resp.text[:500]}")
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
        self._req("POST", f"/v1/experiments/{experiment_id}/runner-result", body)

    def post_failure(self, experiment_id: str, claim_id: str, error: str) -> None:
        self._req("POST", f"/v1/experiments/{experiment_id}/runner-failure",
                  {"claim_id": claim_id, "error": error[:2000]})

    def get_promotions(self) -> list[dict[str, Any]]:
        data = self._req("GET", "/v1/experiments/promotions").json()
        items: list[dict[str, Any]] = data.get("items", []) if isinstance(data, dict) else []
        return items

    def post_promotion_pr(self, experiment_id: str, pr_url: str) -> None:
        self._req("POST", f"/v1/experiments/{experiment_id}/promotion-pr", {"pr_url": pr_url})

    def post_promotion_status(self, experiment_id: str, pr_url: str, state: str) -> None:
        self._req("POST", f"/v1/experiments/{experiment_id}/promotion-status",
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
    k = min(max(1, int(round(len(days) * in_sample_frac))), len(days) - 1)
    return days[k - 1], days[k]


def parse_claim(payload: dict[str, Any]) -> Claim:
    """Accept the v1.1 claim shape; fall back to experiment.evaluation_plan (v1)."""
    exp = payload.get("experiment") if isinstance(payload.get("experiment"), dict) else payload
    assert isinstance(exp, dict)
    exp_id = exp.get("experiment_id") or exp.get("id") or payload.get("experiment_id")
    claim_id = payload.get("claim_id") or exp.get("claim_id")
    if not exp_id or not claim_id:
        raise ClaimError("claim has no experiment_id / claim_id")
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
        phase=str(payload.get("phase") or exp.get("phase") or "primary"),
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
    days = [dr for dr in day_results if lo <= str(dr.date) <= hi]
    rs: list[float] = []
    for dr in days:
        for t in dr.trades:
            try:
                rs.append(float(t.r_multiple))
            except (TypeError, ValueError):
                pass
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


def arm_metrics(day_results: list[Any], claim: Claim) -> dict[str, dict[str, float | int]]:
    return {
        "full": segment_metrics(day_results, claim.start, claim.end),
        "in_sample": segment_metrics(day_results, claim.start, claim.in_sample_end),
        "out_of_sample": segment_metrics(day_results, claim.oos_start, claim.end),
    }


# ---------------------------------------------------------------------------
# Provenance: engine ref, data digest, baseline cache
# ---------------------------------------------------------------------------


def engine_ref(repo: Path = REPO_ROOT) -> str:
    """git sha of the engine; '-dirty' when backtest/ or app/ has local changes."""
    try:
        sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                             capture_output=True, text=True, timeout=10).stdout.strip()
        dirty = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain", "--", "backtest", "app"],
            check=True, capture_output=True, text=True, timeout=10).stdout.strip()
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


def baseline_cache_key(cfg: RunConfig, ref: str, data_digest: str) -> str:
    blob = json.dumps({"config_hash": config_hash(cfg), "start": cfg.start.isoformat(),
                       "end": cfg.end.isoformat(), "engine_ref": ref,
                       "data_manifest": data_digest}, sort_keys=True)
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


def next_deadline(now: datetime, hhmm: str = "07:00", max_hours: float | None = None,
                  ) -> datetime:
    """Next occurrence of hhmm ET after now (optionally capped at now + max_hours)."""
    h, m = (int(x) for x in hhmm.split(":"))
    et = now.astimezone(ET)
    dl = et.replace(hour=h, minute=m, second=0, microsecond=0)
    if dl <= et:
        dl += timedelta(days=1)
    if max_hours is not None:
        dl = min(dl, et + timedelta(hours=max_hours))
    return dl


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
            minute_symbols: Callable[[date], set[str] | None] | None) -> tuple[list[Any], ArmStats]:
    stats = ArmStats()

    def candidate_fn(d: date, params: Any) -> list[Any]:
        if now() >= deadline:
            raise DeadlineExceeded(f"deadline {deadline.isoformat()} reached at {d}")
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
    engine_ref: Callable[[], str] = engine_ref
    data_digest: Callable[[], str | None] = data_manifest_digest
    is_trading_day: Callable[[date], bool] = _is_trading_day


def execute_claim(claim: Claim, *, runs_dir: Path, deadline: datetime,
                  deps: RunnerDeps, catalog_version: str) -> dict[str, Any]:
    """Run both arms for a claim and return the runner-result body."""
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
    digest = deps.data_digest()
    notes: list[str] = []

    # baseline (cached)
    cacheable = digest is not None and ref != "unknown" and not ref.endswith("-dirty")
    key = baseline_cache_key(base_cfg, ref, digest or "none")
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
            notes.append("baseline not cached (dirty engine tree or no data manifest)")
        base_days, base_stats = run_arm(
            base_cfg, bdir if cacheable else runs_dir / claim.experiment_id / claim.phase
            / "baseline", engine=deps.engine, base_candidates=deps.base_candidates,
            deadline=deadline, now=deps.now, minute_symbols=deps.minute_symbols)
        if cacheable:
            _write_json(bdir / "meta.json", {
                "config_hash": config_hash(base_cfg), "start": claim.start.isoformat(),
                "end": claim.end.isoformat(), "engine_ref": ref, "data_manifest": digest,
                "candidates": base_stats.candidates,
                "missing_minute_bars": base_stats.missing_minute_bars, "label": LABEL})
            _write_json(cache_file, _dump_days(base_days))

    vdir = runs_dir / claim.experiment_id / claim.phase / "variant"
    var_days, var_stats = run_arm(
        var_cfg, vdir, engine=deps.engine, base_candidates=deps.base_candidates,
        deadline=deadline, now=deps.now, minute_symbols=deps.minute_symbols)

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
        "catalog_version": catalog_version,
        "baseline_config_hash": config_hash(base_cfg),
        "variant_config_hash": config_hash(var_cfg),
        "arms": {"baseline": arm_metrics(base_days, claim),
                 "variant": arm_metrics(var_days, claim)},
        "runtime_seconds": round(time.monotonic() - t0, 1),
        "label": LABEL,
        "notes": notes,
    }
    _write_json(runs_dir / claim.experiment_id / claim.phase / "runner-result.json", body)
    return body


def run_once(client: AltAgiClient, *, runs_dir: Path, deadline: datetime,
             deps: RunnerDeps | None = None) -> int:
    """Publish catalog, claim one experiment and run it.

    Returns 0 experiment run and posted, 1 the claimed experiment failed (reported),
    2 refused (quiet hours), RC_IDLE nothing queued (204).
    """
    deps = deps or RunnerDeps()
    if in_quiet_hours(deps.now(), deps.is_trading_day):
        logger.error("refusing to run during 07:30-16:15 ET on a trading day")
        return 2
    catalog = build_catalog(engine_ref=deps.engine_ref())
    client.put_catalog(catalog)
    payload = client.claim()
    if payload is None:
        logger.info("no queued experiments")
        return RC_IDLE
    exp_id = claim_id = None
    try:
        exp = payload.get("experiment") if isinstance(payload.get("experiment"), dict) \
            else payload
        exp_id = (exp or {}).get("experiment_id") or (exp or {}).get("id")
        claim_id = payload.get("claim_id")
        claim = parse_claim(payload)
        logger.info("claimed %s phase=%s window=%s..%s overrides=%s", claim.experiment_id,
                    claim.phase, claim.start, claim.end, sorted(claim.overrides))
        body = execute_claim(claim, runs_dir=runs_dir, deadline=deadline, deps=deps,
                             catalog_version=catalog["catalog_version"])
        client.post_result(claim.experiment_id, body)
        logger.info("posted result for %s in %.0fs", claim.experiment_id,
                    body["runtime_seconds"])
        return 0
    except Exception as exc:  # noqa: BLE001 — every failure is reported to alt-agi
        logger.exception("experiment %s failed", exp_id)
        if exp_id and claim_id:
            try:
                client.post_failure(str(exp_id), str(claim_id), f"{type(exc).__name__}: {exc}")
            except Exception:  # noqa: BLE001
                logger.exception("could not post runner-failure for %s", exp_id)
        return 1
