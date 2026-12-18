"""ORB pre-market scan universe — catalyst-first candidate selection.

Builds the ORB watchlist from a TradingView pre-market scan via alt-agi.
Two-pass approach:
  Pass 1 (_filter_scan_candidates_by_tv_data): quality floors on TV metrics
  Pass 2 (build_universe_from_premarket_scan): targeted Alpaca bar refinement
Gap stocks (gap_pct >= threshold) fill the first 20 slots; remaining 10 go to
highest-ADV non-gap stocks. ETF floor (SPY/QQQ) appended last.

Pure functions are fully testable in isolation. Async functions need an Executor.
"""

from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal
from typing import Any

from app.execution.base import Executor
from app.orb_universe import (
    ETF_FLOOR_SYMBOLS,
    STOCK_SLOTS,
    STREAM_SYMBOL_CAP,
    daily_bar_stats,
    fetch_daily_bars,
)
from app.research import alt_orb

logger = logging.getLogger(__name__)


def _filter_scan_candidates_by_tv_data(
    scan_candidates: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Pass 1: filter TradingView scan candidates using their own reported metrics.

    TV already enforces price/volume at scan time (full-tape data). We apply the
    RULE_MANIFEST universe floors (price > $5, ADV >= universe_adv_min_shares =
    1,000,000 shares, ATR > universe_atr_min = $0.50 — the same floors as
    orb_universe._filter_assets_by_bars) and convert units. relative_volume=None
    (premarket: prior-session RVOL is stale) skips the RVOL floor; gap_pct arrives
    in percent and is converted to a fraction. This avoids fetching Alpaca bars for
    all 200 candidates — only survivors proceed to the targeted bar fetch in Pass 2.

    Pure function — no I/O, no side effects, testable in isolation.
    """
    tv_filtered: list[dict[str, Any]] = []
    _reject: dict[str, int] = {"no_data": 0, "price": 0, "adv": 0, "atr": 0, "rvol": 0}
    min_price = Decimal(str(alt_orb.RULE_MANIFEST["universe_price_min"][0]))
    min_adv = Decimal(str(alt_orb.RULE_MANIFEST["universe_adv_min_shares"][0]))
    min_atr = Decimal(str(alt_orb.RULE_MANIFEST["universe_atr_min"][0]))
    for c in scan_candidates:
        sym = c.get("symbol")
        if not sym:
            continue
        try:
            close_raw = c.get("close")
            atr_raw = c.get("atr")
            adv_raw = c.get("avg_volume_10d")
            gap_raw = c.get("gap_pct")
            tv_rvol_raw = c.get("relative_volume")
            if close_raw is None or atr_raw is None:
                _reject["no_data"] += 1
                continue
            prior_close = Decimal(str(close_raw))
            atr_val = Decimal(str(atr_raw))
            adv_shares = Decimal(str(adv_raw)) if adv_raw else Decimal("0")
            adv_dollar = adv_shares * prior_close
            tv_rvol = Decimal(str(tv_rvol_raw)) if tv_rvol_raw is not None else None
            min_rvol = alt_orb.RULE_MANIFEST["rvol_threshold"][0]
            if prior_close <= min_price:
                _reject["price"] += 1
                continue
            if adv_shares < min_adv:
                _reject["adv"] += 1
                continue
            if atr_val <= min_atr:
                _reject["atr"] += 1
                continue
            if tv_rvol is not None and tv_rvol < min_rvol:
                _reject["rvol"] += 1
                continue
            tv_filtered.append(
                {
                    "symbol": sym,
                    "prior_close": prior_close,
                    "atr14": atr_val,
                    "adv_shares": adv_shares,
                    "adv20": adv_dollar,
                    "gap_pct": Decimal(str(gap_raw or 0)) / Decimal("100"),
                    "tv_rvol": tv_rvol,
                    "sector": _sector_of(c),
                }
            )
        except Exception as exc:  # noqa: BLE001 — malformed alt-agi scan row is skipped (fail-open)
            logger.debug("universe_from_scan: skip_tv sym=%s err=%s", sym, exc)
    if any(_reject.values()):
        logger.info(
            "universe_from_scan: tv_pass1_rejections total=%d "
            "no_data=%d price=%d adv=%d atr=%d rvol=%d",
            sum(_reject.values()), _reject["no_data"], _reject["price"],
            _reject["adv"], _reject["atr"], _reject["rvol"],
        )
    return tv_filtered


def _sector_of(row: dict[str, Any]) -> str | None:
    """Normalised TradingView sector, or None when absent/blank."""
    raw = row.get("sector")
    if raw is None:
        return None
    s = str(raw).strip()
    return s or None


def _take_with_sector_cap(
    ordered: list[dict[str, Any]],
    limit: int,
    counts: dict[str, int],
    cap: int,
) -> list[dict[str, Any]]:
    """Take up to ``limit`` items in order, at most ``cap`` per sector.

    ``counts`` is shared across calls so the cap spans all stock slots. Items with
    no sector are never capped (graceful when the scan has no ``sector`` field).
    """
    taken: list[dict[str, Any]] = []
    for item in ordered:
        if len(taken) >= limit:
            break
        sector = item.get("sector")
        if sector:
            if counts.get(sector, 0) >= cap:
                logger.info(
                    "universe_from_scan: sector_cap_skip sym=%s sector=%s cap=%d",
                    item.get("symbol"), sector, cap,
                )
                continue
            counts[sector] = counts.get(sector, 0) + 1
        taken.append(item)
    return taken


def _rank_scan_universe_by_catalyst(
    tv_filtered: list[dict[str, Any]],
    refined: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Merge Alpaca bar refinements into TV-filtered candidates, rank catalyst-first.

    Gap stocks (gap_pct >= threshold) fill the first 20 slots; remaining 10 go to
    highest-ADV non-gap stocks. Each item gets a 1-based rank.

    Pure function — no I/O, testable in isolation.
    """
    universe: list[dict[str, Any]] = []
    for entry in tv_filtered[:STREAM_SYMBOL_CAP]:
        sym = entry["symbol"]
        r = refined.get(sym, {})
        universe.append(
            {
                "symbol": sym,
                "asset_id": sym,
                "atr14": r.get("atr14", entry["atr14"]),
                "adv20": r.get("adv20", entry["adv20"]),
                "adv_shares": r.get("adv_shares", entry["adv_shares"]),
                "prior_close": r.get("prior_close", entry["prior_close"]),
                "gap_pct": entry["gap_pct"],
                "tv_rvol": entry["tv_rvol"],
                "sector": entry.get("sector"),
                "from_scan": True,
            }
        )
    gap_min = alt_orb.RULE_MANIFEST["premarket_gap_min_pct"][0]
    sector_cap = int(alt_orb.RULE_MANIFEST["max_names_per_sector"][0])
    sector_counts: dict[str, int] = {}
    gap_stocks = _take_with_sector_cap(
        sorted(
            [u for u in universe if u["gap_pct"] >= gap_min],
            key=lambda x: x["gap_pct"],
            reverse=True,
        ),
        20,
        sector_counts,
        sector_cap,
    )
    gap_syms = {u["symbol"] for u in gap_stocks}
    adv_stocks = _take_with_sector_cap(
        sorted(
            [u for u in universe if u["symbol"] not in gap_syms],
            key=lambda x: x["adv20"],
            reverse=True,
        ),
        STOCK_SLOTS - len(gap_stocks),
        sector_counts,
        sector_cap,
    )
    universe = gap_stocks + adv_stocks
    for i, item in enumerate(universe):
        item["rank"] = i + 1
    return universe


async def build_universe_from_premarket_scan(
    scan_candidates: list[dict[str, Any]],
    session_date: date,
    executor: Executor,
    feed: str = "iex",
) -> list[dict[str, Any]]:
    """Build ORB universe from alt-agi pre-market scan candidates.

    Fetches daily bars for each symbol to compute ATR14 / ADV, applies price
    and volume filters, then returns a universe list in the same format as
    build_universe(). Gap stocks (gap_pct >= threshold) fill the first 20 slots;
    remaining 10 slots go to highest-ADV non-gap stocks.

    Returns empty list on any error — caller falls back to build_universe().
    """
    if not scan_candidates:
        return []

    symbols = [c["symbol"] for c in scan_candidates if c.get("symbol")]
    if not symbols:
        return []

    logger.info(
        "universe_from_scan: processing %d scan candidates session=%s", len(symbols), session_date
    )

    tv_filtered = _filter_scan_candidates_by_tv_data(scan_candidates)
    logger.info(
        "universe_from_scan: tv_pass1 survivors=%d from %d scan symbols",
        len(tv_filtered),
        len(scan_candidates),
    )

    # Exchange filter: exclude OTC/pink-sheet symbols. TradingView scans include OTC
    # stocks that can show absurd gaps (e.g. 15,000%+). Fetch OTC asset list from
    # Alpaca and reject any survivor on that exchange before bar fetching.
    try:
        otc_assets = await executor.get_assets(
            status="active", asset_class="us_equity", exchange="OTC"
        )
        otc_symbols = {a["symbol"] for a in otc_assets if a.get("symbol")}
        pre_otc = len(tv_filtered)
        tv_filtered = [c for c in tv_filtered if c["symbol"] not in otc_symbols]
        removed = pre_otc - len(tv_filtered)
        if removed:
            logger.info("universe_from_scan: otc_filtered removed=%d symbols", removed)
    except Exception as exc:  # noqa: BLE001 — optional OTC filter; skipped on broker failure
        logger.debug("universe_from_scan: otc_filter_failed err=%s — skipping OTC filter", exc)

    # Pass 2: split-adjusted SIP daily bars for survivors only (<=30 symbols, one request).
    # Refines ATR14 / ADV20 / prior_close; falls back to TradingView values when
    # Alpaca has no history. After refinement, apply production quality floors
    # (ATR > $0.50, price > $5) using Alpaca's computed values — these match the
    # ADV-path floors in orb_universe.py and prevent low-ATR stocks from reaching
    # OR collection where entry_limit_price() can return None.
    survivor_syms = [u["symbol"] for u in tv_filtered[:STREAM_SYMBOL_CAP]]
    refined: dict[str, dict[str, Any]] = {}
    if survivor_syms:
        bar_data = await fetch_daily_bars(executor, survivor_syms, session_date, 60)
        for sym in survivor_syms:
            try:
                stats = daily_bar_stats(bar_data.get(sym, []))
            except Exception as exc:  # noqa: BLE001 — bad bar data drops one symbol, not the build
                logger.debug("adv_calc_failed symbol=%s err=%s", sym, exc)
                continue
            if stats is not None:
                keys = ("prior_close", "atr14", "adv_shares", "adv20")
                refined[sym] = {k: stats[k] for k in keys}

    # Apply production floors using final (Alpaca-refined or TV fallback) values.
    _ATR_FLOOR = Decimal(str(alt_orb.RULE_MANIFEST["universe_atr_min"][0]))
    _PRICE_FLOOR = Decimal(str(alt_orb.RULE_MANIFEST["universe_price_min"][0]))
    _ADV_FLOOR = Decimal(str(alt_orb.RULE_MANIFEST["universe_adv_min_shares"][0]))
    passing: list[dict[str, Any]] = []
    for entry in tv_filtered:
        sym = entry["symbol"]
        r = refined.get(sym)
        final_atr = r["atr14"] if r else entry["atr14"]
        final_close = r["prior_close"] if r else entry["prior_close"]
        final_adv = Decimal(str(r["adv_shares"])) if r else entry["adv_shares"]
        if final_atr <= _ATR_FLOOR or final_close <= _PRICE_FLOOR or final_adv < _ADV_FLOOR:
            logger.debug(
                "universe_from_scan: quality_floor_filtered sym=%s atr=%s close=%s adv=%s",
                sym, final_atr, final_close, final_adv,
            )
            continue
        passing.append(entry)
    tv_filtered = passing

    universe = _rank_scan_universe_by_catalyst(tv_filtered, refined)
    logger.info(
        "universe_from_scan: built %d candidates from %d scan symbols", len(universe), len(symbols)
    )
    return universe


async def _add_etf_floor_to_universe(
    universe: list[dict[str, Any]],
    session_date: date,
    executor: Executor,
    feed: str,
) -> None:
    """Append SPY and QQQ to the universe as permanent ETF floor candidates.

    ETFs have valid ORB setups on 100% of trading days (QQQ: 61% win rate,
    +0.26R/trade — ORB Setups research 2026). They are added after the scan
    universe so rank-based sorting places higher-RVOL individual stocks first;
    ETFs only fill remaining candidate slots and are exempt from the RVOL threshold
    (see _compute_ranked_candidates). Modifies `universe` in place.

    An ETF without daily bars is skipped — sizing from hard-coded prices/ATR would
    size real orders on stale numbers.
    """
    etf_syms_in_universe = {u["symbol"] for u in universe}
    etf_floor_needed = [s for s in ETF_FLOOR_SYMBOLS if s not in etf_syms_in_universe]
    if not etf_floor_needed:
        return

    etf_bars = await fetch_daily_bars(executor, etf_floor_needed, session_date, 45)
    added: list[str] = []
    for etf_sym in etf_floor_needed:
        try:
            stats = daily_bar_stats(etf_bars.get(etf_sym, []))
        except Exception as exc:  # noqa: BLE001 — bad bar data: ETF floor entry skipped
            logger.debug("etf_atr_calc_failed sym=%s err=%s", etf_sym, exc)
            stats = None
        if stats is None:
            logger.warning("etf_floor_skipped sym=%s reason=NO_DAILY_BARS", etf_sym)
            continue
        universe.append(
            {
                "symbol": etf_sym,
                "asset_id": etf_sym,
                "atr14": stats["atr14"],
                "adv20": stats["adv20"],
                "adv_shares": stats["adv_shares"],
                "prior_close": stats["prior_close"],
                "gap_pct": Decimal("0"),
                "tv_rvol": None,
                "from_scan": False,
                "is_etf_floor": True,
            }
        )
        added.append(etf_sym)
    logger.info("etf_floor_added symbols=%s", added)
