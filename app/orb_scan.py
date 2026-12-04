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

import asyncio
import logging
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from app.execution.base import Executor
from app.research import alt_orb

logger = logging.getLogger(__name__)


def _filter_scan_candidates_by_tv_data(
    scan_candidates: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Pass 1: filter TradingView scan candidates using their own reported metrics.

    TV already enforces price/volume at scan time (full-tape data). We apply
    quality floors (price > $5, ADV > 300k shares, ATR > $0.10) and convert
    units. This avoids fetching Alpaca bars for all 200 candidates — only
    survivors proceed to the targeted Alpaca bar fetch in Pass 2.

    Pure function — no I/O, no side effects, testable in isolation.
    """
    tv_filtered: list[dict[str, Any]] = []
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
                continue
            prior_close = Decimal(str(close_raw))
            atr_val = Decimal(str(atr_raw))
            adv_shares = Decimal(str(adv_raw)) if adv_raw else Decimal("0")
            adv_dollar = adv_shares * prior_close
            tv_rvol = Decimal(str(tv_rvol_raw)) if tv_rvol_raw is not None else None
            min_rvol = alt_orb.RULE_MANIFEST["rvol_threshold"][0]
            if (
                prior_close <= Decimal("5")
                or adv_shares < Decimal("300000")
                or atr_val <= Decimal("0.10")
                or (tv_rvol is not None and tv_rvol < min_rvol)
            ):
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
                }
            )
        except Exception as exc:
            logger.debug("universe_from_scan: skip_tv sym=%s err=%s", sym, exc)
    return tv_filtered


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
    for entry in tv_filtered[:30]:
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
                "from_scan": True,
            }
        )
    gap_min = alt_orb.RULE_MANIFEST["premarket_gap_min_pct"][0]
    gap_stocks = sorted(
        [u for u in universe if u["gap_pct"] >= gap_min],
        key=lambda x: x["gap_pct"],
        reverse=True,
    )[:20]
    gap_syms = {u["symbol"] for u in gap_stocks}
    adv_stocks = sorted(
        [u for u in universe if u["symbol"] not in gap_syms],
        key=lambda x: x["adv20"],
        reverse=True,
    )[:10]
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

    end_dt = session_date.isoformat()
    start_dt = (session_date - timedelta(days=60)).isoformat()
    bar_data: dict[str, Any] = {}

    batch_size = 100
    for i in range(0, len(symbols), batch_size):
        batch = symbols[i : i + batch_size]
        try:
            bars = await executor.get_bars(
                batch,
                start_dt,
                end_dt,
                timeframe="1Day",
                feed=feed,
                limit=1000,
            )
            bar_data.update(bars)
        except Exception as exc:
            logger.warning("universe_from_scan: bar fetch failed batch_start=%d err=%s", i, exc)
        await asyncio.sleep(0.12)

    tv_filtered = _filter_scan_candidates_by_tv_data(scan_candidates)
    logger.info(
        "universe_from_scan: tv_pass1 survivors=%d from %d scan symbols",
        len(tv_filtered),
        len(scan_candidates),
    )

    # Pass 2: targeted Alpaca bar fetch for survivors only (<=30 symbols).
    # Refines ATR14 / ADV20 / prior_close with Alpaca's authoritative daily bars
    # where available. Falls back to TradingView values when Alpaca has no history.
    survivor_syms = [u["symbol"] for u in tv_filtered[:30]]
    refined: dict[str, dict[str, Any]] = {}
    if survivor_syms and bar_data:

        class _ScanBar:
            __slots__ = ("high", "low", "close", "volume")

            def __init__(self, b: Any) -> None:
                self.high = Decimal(str(b["h"]))
                self.low = Decimal(str(b["l"]))
                self.close = Decimal(str(b["c"]))
                self.volume = int(b["v"])

        for sym in survivor_syms:
            bars = bar_data.get(sym, [])
            if len(bars) < 15:
                continue
            try:
                bar_objs = [_ScanBar(b) for b in bars]
                lookback = bar_objs[-20:]
                refined[sym] = {
                    "prior_close": bar_objs[-1].close,
                    "atr14": alt_orb.atr14(bar_objs),
                    "adv_shares": Decimal(sum(b.volume for b in lookback)) / Decimal(len(lookback)),
                    "adv20": Decimal(sum(b.close * b.volume for b in lookback))
                    / Decimal(len(lookback)),
                }
            except Exception as exc:
                logger.debug("adv_calc_failed symbol=%s err=%s", sym, exc)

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
    ETFs only fill remaining candidate slots. tv_rvol=1.0 sets the minimum
    qualifying threshold. Modifies `universe` in place.
    """
    etf_syms_in_universe = {u["symbol"] for u in universe}
    etf_floor_needed = [sym for sym in ("QQQ", "SPY") if sym not in etf_syms_in_universe]
    if not etf_floor_needed:
        return

    try:
        etf_bars = await executor.get_bars(
            etf_floor_needed,
            (session_date - timedelta(days=30)).isoformat(),
            session_date.isoformat(),
            timeframe="1Day",
            feed=feed,
            limit=100,
        )
    except Exception as exc:
        logger.warning("etf_floor_bar_fetch_failed err=%s — using defaults", exc)
        etf_bars = {}

    class _EtfBar:
        __slots__ = ("high", "low", "close", "volume")

        def __init__(self, b: Any) -> None:
            self.high = Decimal(str(b["h"]))
            self.low = Decimal(str(b["l"]))
            self.close = Decimal(str(b["c"]))
            self.volume = int(b["v"])

    for etf_sym in etf_floor_needed:
        bars = etf_bars.get(etf_sym, [])
        atr_val = Decimal("7") if etf_sym == "SPY" else Decimal("8")
        prior_close = Decimal("550") if etf_sym == "SPY" else Decimal("480")
        adv_shares = Decimal("80000000") if etf_sym == "SPY" else Decimal("50000000")
        if len(bars) >= 15:
            try:
                bar_objs = [_EtfBar(b) for b in bars]
                prior_close = bar_objs[-1].close
                atr_val = alt_orb.atr14(bar_objs)
                lookback = bar_objs[-20:]
                adv_shares = Decimal(sum(b.volume for b in lookback)) / Decimal(len(lookback))
            except Exception as exc:
                logger.debug("etf_atr_calc_failed sym=%s err=%s — using defaults", etf_sym, exc)
        universe.append(
            {
                "symbol": etf_sym,
                "asset_id": etf_sym,
                "atr14": atr_val,
                "adv20": adv_shares * prior_close,
                "adv_shares": adv_shares,
                "prior_close": prior_close,
                "gap_pct": Decimal("0"),
                "tv_rvol": Decimal("1.0"),
                "from_scan": False,
                "is_etf_floor": True,
            }
        )
    logger.info("etf_floor_added symbols=%s", etf_floor_needed)
