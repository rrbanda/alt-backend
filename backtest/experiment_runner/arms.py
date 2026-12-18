"""Running arms in-process: the engine / candidate defaults, ``run_arm``,
``compute_arms`` (both arms at every corner + metrics) and the ``modes`` shape check."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from backtest.config import RunConfig, config_hash
from backtest.experiment_catalog import (
    PESSIMISTIC_CORNER,
    Corner,
    build_run_config,
    engine_features,
    forward_arm_overrides,
    validate_overrides,
    validate_playbook,
)
from backtest.experiment_metrics import arm_metrics
from backtest.experiment_runner.budget import PROJECTION_SAFETY, ArmDayRate, WorkBudget
from backtest.experiment_runner.claims import Claim, phase_dir
from backtest.experiment_runner.common import (
    LABEL,
    CandidateFn,
    DeadlineExceeded,
    Engine,
    EquityPinMissing,
    WindowTooLong,
    _write_json,
)
from backtest.experiment_runner.digests import (
    _SHA40,
    _SHA64,
    UncleanCheckout,
    _dump_days,
    _load_days,
    baseline_cache_key,
    baseline_digest,
)
from backtest.experiment_runner.schedule import (
    _is_trading_day,
    full_night_seconds,
    in_quiet_hours,
)

if TYPE_CHECKING:
    from backtest.experiment_runner.runner import RunnerDeps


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


def compute_arms(claim: Claim, *, runs_dir: Path, deadline: datetime,  # noqa: C901 — refactor debt (split this function)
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
