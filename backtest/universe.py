"""Per-day candidate universe from cached Parquet files.

Reads prefilter/{year}.parquet and opening5/{year}.parquet.
No network calls. No look-ahead: only uses data with date < d for prefilter,
and opening5 bars for d itself (which are known at OR finalization time 09:35 ET).

RVOL baseline: 14 previous sessions' opening5 volumes for the same symbol.
If any baseline session is missing for a symbol, rvol is None → excluded.
"""

from __future__ import annotations

import functools
import logging
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

logger = logging.getLogger(__name__)

RVOL_LOOKBACK = 14
_ETF_FLOOR = ("SPY", "QQQ")  # same set as app.orb_universe.ETF_FLOOR_SYMBOLS


@dataclass
class Candidate:
    symbol: str
    side: Literal["long", "short"]
    rvol: Decimal
    rvol_rank: int
    atr14: Decimal
    or_open: Decimal
    or_high: Decimal
    or_low: Decimal
    or_close: Decimal
    or_volume: int
    prior_close: Decimal
    # production_confirm_limit only: live keeps bearish/doji ORs in the ranked top 20 and
    # rejects them at entry (BEARISH_OR_DOJI); ETF-floor names get a market order.
    is_bullish: bool = True
    is_etf_floor: bool = False


def split_factor(row: Any) -> Decimal:
    """raw / split-adjusted prior close from a prefilter row; 1 when unknown. Pure.

    Multiplying a split-adjusted price by this gives the price as it actually traded,
    which is what absolute thresholds (the $5 floor) must compare against.
    """
    raw = row.get("prior_close_raw") if hasattr(row, "get") else None
    adj = row.get("prior_close") if hasattr(row, "get") else None
    try:
        if raw in (None, "") or adj in (None, "") or str(raw) == "nan":
            return Decimal(1)
        r, a = Decimal(str(raw)), Decimal(str(adj))
        return r / a if a > 0 and r > 0 else Decimal(1)
    except (ArithmeticError, ValueError, TypeError):
        # unparseable / NaN closes (decimal.InvalidOperation): factor unknown -> 1, as documented
        return Decimal(1)


# Per-file caches (keyed on path + mtime, so a rewritten cache file is re-read). The
# engine calls build_candidates once per simulated day per arm; re-reading a whole
# year of parquet and iterating it row by row each time cost ~20 s/day and made a
# 3-corner x 2-arm experiment take ~25 h (2026-12-17 nightly run aborted on its
# deadline projection). Values are converted exactly as before at use time.
@functools.lru_cache(maxsize=4)
def _prefilter_by_date(path: str, mtime_ns: int) -> dict[str, list[dict[str, Any]]]:
    from backtest.cache import read_parquet  # noqa: PLC0415
    by_date: dict[str, list[dict[str, Any]]] = {}
    for row in read_parquet(Path(path)).to_dict("records"):
        by_date.setdefault(str(row["date"]), []).append(row)
    return by_date


@functools.lru_cache(maxsize=4)
def _opening5_lookup(path: str, mtime_ns: int) -> dict[tuple[str, str], dict[str, Any]]:
    from backtest.cache import read_parquet  # noqa: PLC0415
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for row in read_parquet(Path(path)).to_dict("records"):
        out[(str(row["date"]), str(row["symbol"]))] = {
            "volume": int(row.get("volume", 0) or 0),
            "open": str(row.get("open", "")),
            "high": str(row.get("high", "")),
            "low": str(row.get("low", "")),
            "close": str(row.get("close", "")),
        }
    return out


def _prefilter_lookup(
    d: date, restrict_to: set[str] | frozenset[str] | None
) -> dict[str, dict] | None:  # type: ignore[type-arg]
    """symbol -> {atr14, adv14, prior_close, split_factor} for day d; None = no rows."""
    from backtest.cache import DATA_ROOT  # noqa: PLC0415

    d_iso = d.isoformat()
    prefilter_path = DATA_ROOT / "prefilter" / f"{d.year}.parquet"
    if not prefilter_path.exists():
        logger.debug("build_candidates %s: no prefilter file", d_iso)
        return None

    try:
        day_rows = _prefilter_by_date(str(prefilter_path), prefilter_path.stat().st_mtime_ns).get(d_iso)
    except Exception as exc:
        logger.warning("build_candidates %s: failed to read prefilter: %s", d_iso, exc,
                       exc_info=True)
        return None
    if not day_rows:
        return None

    pf_lookup: dict[str, dict] = {}  # type: ignore[type-arg]
    for row in day_rows:
        sym = str(row["symbol"])
        if restrict_to is not None and sym not in restrict_to:
            continue
        pf_lookup[sym] = {
            "atr14": Decimal(str(row["atr14"])),
            "adv14": Decimal(str(row["adv14"])),
            "prior_close": Decimal(str(row["prior_close"])),
            "split_factor": split_factor(row),
        }
    return pf_lookup


def _opening5_window(d: date) -> dict[tuple[str, str], dict]:  # type: ignore[type-arg]
    """opening5 bars from the prior and current year (covers the year boundary)."""
    from backtest.cache import DATA_ROOT  # noqa: PLC0415

    all_op5: dict[tuple[str, str], dict] = {}  # type: ignore[type-arg]
    for yr in range(d.year - 1, d.year + 1):
        p = DATA_ROOT / "opening5" / f"{yr}.parquet"
        if p.exists():
            try:
                all_op5.update(_opening5_lookup(str(p), p.stat().st_mtime_ns))
            except Exception as exc:
                logger.warning("build_candidates: failed reading opening5 %d: %s", yr, exc,
                               exc_info=True)
    return all_op5


def _baseline_dates(d: date) -> list[str]:
    """The RVOL_LOOKBACK trading days before d (a 30-calendar-day window)."""
    from backtest.calendar import trading_days  # noqa: PLC0415

    window_start = date.fromordinal(d.toordinal() - 30)
    baseline_tdays = trading_days(window_start, date.fromordinal(d.toordinal() - 1))
    return [dd.isoformat() for dd in baseline_tdays[-RVOL_LOOKBACK:]]


def _live_filters_ok(
    params: Any, live_ranking: bool, or_high: Decimal, or_low: Decimal, atr: Decimal
) -> bool:
    """Live pre-ranking drops: invalid range, or no tradable entry limit above OR_high."""
    from app.research.alt_orb import entry_limit_price, is_range_valid  # noqa: PLC0415

    if params.range_filter and not is_range_valid(or_high, or_low, atr=atr)[0]:
        return False
    if live_ranking:
        try:
            return entry_limit_price(or_high, atr) is not None
        except ValueError:
            return False
    return True


def _candidate_side(
    params: Any, live_ranking: bool, or_open: Decimal, or_close: Decimal
) -> Literal["long", "short"] | None:
    """Direction filter; None = skip (doji, or a side the params disallow)."""
    if live_ranking:
        return "long"  # long-only live; bearish/doji rejected at entry, not here
    if or_close == or_open:
        return None  # doji — skip
    side: Literal["long", "short"] = "long" if or_close > or_open else "short"
    if side == "long" and not params.allow_long:
        return None
    if side == "short" and not params.allow_short:
        return None
    return side


def _score_symbol(
    sym: str, pf: dict, or_data: dict,  # type: ignore[type-arg]
    params: Any, live_ranking: bool,
    all_op5: dict[tuple[str, str], dict],  # type: ignore[type-arg]
    baseline_dates: list[str], has_full_baseline: bool,
) -> tuple[Decimal, str, dict] | None:  # type: ignore[type-arg]
    """(rvol, symbol, data) for a symbol passing every filter, else None."""
    from app.research.alt_orb import rvol as compute_rvol  # noqa: PLC0415

    or_open = Decimal(or_data["open"]) if or_data["open"] else None
    or_high = Decimal(or_data["high"]) if or_data["high"] else None
    or_low = Decimal(or_data["low"]) if or_data["low"] else None
    or_close = Decimal(or_data["close"]) if or_data["close"] else None
    or_volume = int(or_data["volume"])

    if any(v is None for v in (or_open, or_high, or_low, or_close)):
        return None

    assert or_open is not None and or_high is not None
    assert or_low is not None and or_close is not None

    side = _candidate_side(params, live_ranking, or_open, or_close)
    if side is None:
        return None

    # Price filter on the UNADJUSTED open: bars are split-adjusted, so scale by
    # raw/adjusted prior close (the future split factor; exact except on a split day).
    if or_open * pf["split_factor"] <= params.min_open_price:
        return None

    # RVOL computation
    if not has_full_baseline:
        return None

    baseline_vols: list[int | None] = []
    for bd in baseline_dates:
        key = (bd, sym)
        if key in all_op5:
            baseline_vols.append(all_op5[key]["volume"])
        else:
            baseline_vols.append(None)  # missing session → rvol will be None

    rv = compute_rvol(or_volume, baseline_vols)
    if rv is None or rv < params.rvol_min:
        return None
    if not _live_filters_ok(params, live_ranking, or_high, or_low, pf["atr14"]):
        return None

    return (rv, sym, {
        "or_open": or_open,
        "or_high": or_high,
        "or_low": or_low,
        "or_close": or_close,
        "or_volume": or_volume,
        "atr14": pf["atr14"],
        "prior_close": pf["prior_close"],
        "side": side,
        "rvol": rv,
    })


def _etf_floor_scored(
    params: Any, live_ranking: bool, present_syms: set[str],
    pf_lookup: dict[str, dict], today_or: dict[str, dict],  # type: ignore[type-arg]
    all_op5: dict[tuple[str, str], dict],  # type: ignore[type-arg]
    baseline_dates: list[str], has_full_baseline: bool,
) -> list[tuple[Decimal, str, dict]]:  # type: ignore[type-arg]
    """ETF floor (live: app/orb_scan.py _add_etf_floor_to_universe appends SPY/QQQ to the
    universe only when absent; app/orb_or_collection.py _compute_ranked_candidates then
    exempts them from the RVOL threshold but still requires an OR snapshot, an IEX
    baseline (real RVOL, ranked by it), a valid range and a tradable entry limit).
    A name that qualified on merit is NOT a floor name — live flags only appended ones."""
    from app.research.alt_orb import rvol as compute_rvol  # noqa: PLC0415

    out: list[tuple[Decimal, str, dict]] = []  # type: ignore[type-arg]
    for etf in _ETF_FLOOR:
        if etf in present_syms or etf not in pf_lookup or not has_full_baseline:
            continue
        or_data = today_or.get(etf)
        if or_data is None or not all(
            or_data[k] for k in ("open", "high", "low", "close")
        ):
            continue  # live: no OR snapshot -> never a candidate
        pf = pf_lookup[etf]
        e_open, e_high = Decimal(or_data["open"]), Decimal(or_data["high"])
        e_low, e_close = Decimal(or_data["low"]), Decimal(or_data["close"])
        e_volume = int(or_data["volume"])
        e_rv = compute_rvol(e_volume, [
            all_op5[(bd, etf)]["volume"] if (bd, etf) in all_op5 else None
            for bd in baseline_dates
        ])
        if e_rv is None:
            continue  # live: NO_IEX_BASELINE
        if not _live_filters_ok(params, live_ranking, e_high, e_low, pf["atr14"]):
            continue
        out.append((e_rv, etf, {
            "or_open": e_open,
            "or_high": e_high,
            "or_low": e_low,
            "or_close": e_close,
            "or_volume": e_volume,
            "atr14": pf["atr14"],
            "prior_close": pf["prior_close"],
            "side": "long",
            "rvol": e_rv,
            "is_etf_floor": True,
        }))
    return out


def _ranked_candidates(top: list[tuple[Decimal, str, dict]]) -> list[Candidate]:  # type: ignore[type-arg]
    candidates = []
    for rank, (_rv, sym, data) in enumerate(top, start=1):
        candidates.append(Candidate(
            symbol=sym,
            side=data["side"],
            rvol=data["rvol"],
            rvol_rank=rank,
            atr14=data["atr14"],
            or_open=data["or_open"],
            or_high=data["or_high"],
            or_low=data["or_low"],
            or_close=data["or_close"],
            or_volume=data["or_volume"],
            prior_close=data["prior_close"],
            is_bullish=data["or_close"] > data["or_open"],
            is_etf_floor=bool(data.get("is_etf_floor", False)),
        ))
    return candidates


def build_candidates(
    d: date,
    params: StrategyParams,  # type: ignore[name-defined]  # noqa: F821
    restrict_to: set[str] | frozenset[str] | None = None,
) -> list[Candidate]:
    """Return ranked candidates for trading day d using cached data.

    Steps:
    1. Load prefilter data for d (uses only bars with date < d — no look-ahead).
    2. Load opening5 bar for d and the 14 prior sessions.
    3. Compute RVOL for each symbol.
    4. Apply filters: or_open > min_open_price, rvol >= rvol_min.
    5. Determine direction: or_close > or_open -> long; < -> short; == -> doji, skip.
    6. Drop per allow_long / allow_short.
    7. Sort by rvol desc, then symbol asc (deterministic tie-break), take top_n.

    ``restrict_to`` (variants): rank only inside this symbol set, e.g. the worker's
    09:25 premarket-narrowed universe. None = the paper's full eligible universe.
    """
    pf_lookup = _prefilter_lookup(d, restrict_to)
    if pf_lookup is None:
        return []

    d_iso = d.isoformat()
    all_op5 = _opening5_window(d)
    baseline_dates = _baseline_dates(d)
    # Need exactly RVOL_LOOKBACK sessions for a valid rvol
    has_full_baseline = len(baseline_dates) == RVOL_LOOKBACK

    # Today's opening5 data
    today_or: dict[str, dict] = {}  # type: ignore[type-arg]
    for sym in pf_lookup:
        key = (d_iso, sym)
        if key in all_op5:
            today_or[sym] = all_op5[key]

    # Live ranking (app/orb_or_collection.py:_compute_ranked_candidates) keeps bearish /
    # doji ORs in the top 20 (rejected later at entry) and drops, BEFORE ranking, names
    # failing is_range_valid or without a tradable entry limit above OR_high.
    live_ranking = params.entry_mode == "production_confirm_limit"

    scored: list[tuple[Decimal, str, dict]] = []  # type: ignore[type-arg]
    for sym, pf in pf_lookup.items():
        or_data = today_or.get(sym)
        if or_data is None:
            continue  # no opening5 bar → no RVOL → excluded
        entry = _score_symbol(sym, pf, or_data, params, live_ranking, all_op5,
                              baseline_dates, has_full_baseline)
        if entry is not None:
            scored.append(entry)

    if params.include_etf_floor:
        scored.extend(_etf_floor_scored(
            params, live_ranking, {s for _, s, _ in scored}, pf_lookup, today_or, all_op5,
            baseline_dates, has_full_baseline,
        ))

    # Sort: rvol desc, then symbol asc (deterministic) — floor names rank by real RVOL
    scored.sort(key=lambda x: (-float(x[0]), x[1]))

    return _ranked_candidates(scored[:params.top_n])
