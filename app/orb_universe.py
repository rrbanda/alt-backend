"""ORB universe building — pre-market scan fetch and universe construction.

Extracted from orb_worker.py. These functions fetch candidates from alt-agi,
apply filters, and collect opening range data. No session state dependency.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import httpx
import structlog
from sqlalchemy import text

from app.config import settings
from app.database import async_session_factory as _sessions
from app.orb_utilities import ET, _et
from app.research import alt_orb

if TYPE_CHECKING:
    pass

logger = structlog.get_logger(__name__)

# ---------------------------------------------------------------------------
# Sector rotation filter
# ---------------------------------------------------------------------------
# Maps GICS sector names (from TradingView scan) to their SPDR sector ETFs.
# Used to block ORB entries when a sector ETF is below its 5-day SMA — a sign
# that the sector has macro headwind that will suppress individual stock breakouts.
_SECTOR_ETF_MAP: dict[str, str] = {
    "Technology": "XLK",
    "Financial Services": "XLF",
    "Healthcare": "XLV",
    "Consumer Cyclical": "XLY",
    "Consumer Defensive": "XLP",
    "Energy": "XLE",
    "Industrials": "XLI",
    "Basic Materials": "XLB",
    "Real Estate": "XLRE",
    "Utilities": "XLU",
    "Communication Services": "XLC",
}


async def fetch_sector_sma_state(
    executor: Any,  # AlpacaExecutor at runtime
    session_date: date,
    sma_days: int = 5,
) -> dict[str, bool]:
    """Return a dict mapping sector ETF symbol → True if ETF is above its N-day SMA.

    Fetches the last N+1 daily bars for each sector ETF. Returns True when the
    latest close is above the N-day simple moving average of closes.
    Returns {} on any error (caller treats missing sector as allowed — fail-open).
    """
    cfg = alt_orb.config()
    enabled = cfg["rules"].get("sector_rotation_filter_enabled", {}).get("value", "False")
    if enabled.lower() != "true":
        return {}

    etf_symbols = list(set(_SECTOR_ETF_MAP.values()))
    start = (session_date - timedelta(days=sma_days * 2)).isoformat()  # extra buffer for holidays
    end = session_date.isoformat()

    try:
        bars = await executor.get_bars(etf_symbols, start, end)
    except Exception as exc:
        logger.warning("sector_sma_fetch_failed err=%s — skipping sector filter", exc)
        return {}

    result: dict[str, bool] = {}
    for sym in etf_symbols:
        sym_bars = sorted(
            [b for b in (bars.get(sym) or [])],
            key=lambda b: getattr(b, "timestamp", b) if hasattr(b, "timestamp") else b,
        )
        if len(sym_bars) < sma_days + 1:
            result[sym] = True  # insufficient data → allow (fail-open)
            continue
        recent = sym_bars[-sma_days - 1 :]  # last N+1 bars
        closes = [float(getattr(b, "close", 0)) for b in recent]
        sma = sum(closes[:-1]) / sma_days  # SMA of the N bars before today
        latest_close = closes[-1]
        result[sym] = latest_close >= sma
        logger.debug(
            "sector_sma sym=%s close=%.2f sma=%.2f above_sma=%s",
            sym,
            latest_close,
            sma,
            result[sym],
        )

    return result


def is_sector_allowed(
    candidate: dict[str, Any],
    sector_sma_state: dict[str, bool],
) -> bool:
    """Return True if the candidate's sector ETF is above its SMA (or no data).

    ETF floor candidates (SPY, QQQ) are always allowed — they ARE the market.
    Returns True (allow) when sector is unknown or filter is disabled.
    """
    if candidate.get("is_etf_floor"):
        return True  # ETF floor always allowed

    if not sector_sma_state:
        return True  # filter disabled or fetch failed — fail-open

    sector = candidate.get("sector", "")
    etf = _SECTOR_ETF_MAP.get(sector)
    if not etf:
        return True  # unknown sector → allow

    allowed = sector_sma_state.get(etf, True)
    if not allowed:
        logger.info(
            "sector_rotation_blocked symbol=%s sector=%s etf=%s — below 5-day SMA",
            candidate.get("symbol"),
            sector,
            etf,
        )
    return allowed


async def _fetch_premarket_scan_symbols(session_date: str) -> list[dict[str, Any]]:
    """Fetch pre-market scan candidates from alt-agi /v1/premarket-scan.

    Returns list of candidate dicts (symbol, gap_pct, relative_volume, …)
    or empty list if alt-agi is unavailable, not configured, or scan not ready.
    Always fails open — empty list causes ADV fallback in build_universe.
    """
    if not getattr(settings, "ALT_AGI_PREMARKET_SCAN_ENABLED", True):
        return []
    agi_url = getattr(settings, "ALT_AGI_API_URL", "")
    agi_token = getattr(settings, "ALT_AGI_API_TOKEN", "")
    if not agi_url:
        logger.debug("premarket_scan: ALT_AGI_API_URL not configured — using ADV fallback")
        return []

    url = f"{agi_url.rstrip('/')}/v1/premarket-scan"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            headers = {"Authorization": f"Bearer {agi_token}"} if agi_token else {}
            resp = await client.get(url, params={"session_date": session_date}, headers=headers)
        if resp.status_code != 200:
            logger.debug(
                "premarket_scan: alt-agi returned %d — using ADV fallback", resp.status_code
            )
            return []
        data = resp.json()
        if not data.get("available"):
            logger.debug("premarket_scan: not available — using ADV fallback")
            return []
        candidates = data.get("candidates", [])
        logger.info(
            "premarket_scan: fetched %d candidates session=%s", len(candidates), session_date
        )
        return list(candidates)
    except Exception as exc:
        logger.debug("premarket_scan: fetch failed err=%s — using ADV fallback", exc)
        return []


def _filter_assets_by_bars(
    syms: list[str],
    bar_data: dict[str, list[dict[str, Any]]],
    asset_by_symbol: dict[str, Any],
) -> list[dict[str, Any]]:
    """Filter and score assets using daily bar data — pure, no I/O.

    Applies quality floors (prior_close > $5, adv_shares >= 1M, atr14 > $0.50),
    computes gap_pct approximation, and returns all qualifying candidates.
    Caller is responsible for ranking and slot allocation.
    """
    universe: list[dict[str, Any]] = []
    for sym, bars in bar_data.items():
        if len(bars) < 15:
            continue
        try:

            class _Bar:
                __slots__ = ("high", "low", "close", "volume")

                def __init__(self, b: dict[str, Any]) -> None:
                    self.high = Decimal(str(b["h"]))
                    self.low = Decimal(str(b["l"]))
                    self.close = Decimal(str(b["c"]))
                    self.volume = int(b["v"])

            bar_objs = [_Bar(b) for b in bars]
            prior_close = bar_objs[-1].close
            atr_val = alt_orb.atr14(bar_objs)
            lookback = bar_objs[-20:]
            adv_shares = Decimal(sum(b.volume for b in lookback)) / Decimal(len(lookback))
            adv_dollar = Decimal(sum(b.close * b.volume for b in lookback)) / Decimal(len(lookback))

            if (
                prior_close <= Decimal("5")
                or adv_shares < Decimal("1000000")
                or atr_val <= Decimal("0.50")
            ):
                continue

            a = asset_by_symbol.get(sym)
            if not a:
                continue

            gap_pct = (
                (bar_objs[-1].close - bar_objs[-2].close) / bar_objs[-2].close
                if len(bar_objs) >= 2
                else Decimal("0")
            )
            universe.append(
                {
                    "symbol": sym,
                    "asset_id": a["id"],
                    "atr14": atr_val,
                    "adv20": adv_dollar,
                    "adv_shares": adv_shares,
                    "prior_close": prior_close,
                    "gap_pct": gap_pct,
                }
            )
        except Exception as exc:
            logger.debug("universe_filter_skip symbol=%s err=%s", sym, exc)
    return universe


async def build_universe(
    session_date: date,
    executor: Any,  # AlpacaExecutor at runtime; get_assets/get_bars not on base Executor
    feed: str = "iex",
) -> list[dict[str, Any]]:
    """Build premarket universe: top-30 US common stocks by ADV.

    Filters: prior_close > $5, adv_shares >= 1_000_000, atr14 > $0.50.
    Returns top-30 by dollar ADV (IEX WebSocket limit for paper).
    ETFs, warrants, preferreds excluded via asset_class filter.
    """
    assets = await executor.get_assets(status="active", asset_class="us_equity")

    # Alpaca's us_equity class includes ETFs — there is no reliable type-field filter.
    # We exclude OTC and require tradable=true; ETF exclusion is UNVERIFIED per rule manifest.
    # This limitation is disclosed in the strategy config and logged below.
    common = [
        a
        for a in assets
        if a.get("tradable")
        and a.get("exchange") not in ("OTC",)
        and a.get("status") == "active"
        and a.get("class") == "us_equity"
    ]
    logger.info(
        "universe_assets_fetched total=%d tradable_us_equity=%d "
        "NOTE:ETF_EXCLUSION_UNVERIFIED_us_equity_includes_ETFs",
        len(assets),
        len(common),
    )

    # F7: process ALL common stocks, not capped at 500
    syms = [a["symbol"] for a in common]
    end_dt = session_date.isoformat()
    start_dt = (session_date - timedelta(days=45)).isoformat()
    bar_data: dict[str, list[dict[str, Any]]] = {}

    batch_size = 100  # Alpaca allows up to 100 symbols per bars request
    for i in range(0, len(syms), batch_size):
        batch = syms[i : i + batch_size]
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
            logger.warning("universe_bar_fetch_error batch_start=%d err=%s", i, exc)
        await asyncio.sleep(0.12)  # ~8 req/s — stay within rate limits

    asset_by_symbol = {a["symbol"]: a for a in common}
    universe = _filter_assets_by_bars(syms, bar_data, asset_by_symbol)

    universe.sort(key=lambda x: x["adv20"], reverse=True)
    universe = universe[:30]  # IEX cap: 30 WebSocket symbols

    # Catalyst-first slot allocation: stocks with >= 2% gap from prior close get priority
    # slots (top 20). Remaining 10 slots filled by ADV rank. Ensures high-catalyst names
    # are watched even if they don't rank by historical ADV.
    gap_min = alt_orb.RULE_MANIFEST["premarket_gap_min_pct"][0]
    gap_stocks = sorted(
        [u for u in universe if u.get("gap_pct", Decimal("0")) >= gap_min],
        key=lambda x: x["gap_pct"],
        reverse=True,
    )[:20]
    gap_syms = {u["symbol"] for u in gap_stocks}
    adv_stocks = [u for u in universe if u["symbol"] not in gap_syms][:10]
    universe = gap_stocks + adv_stocks
    for i, item in enumerate(universe):
        item["rank"] = i + 1

    # Fetch actual pre-market bars to compute today's gap from prior close.
    # Overwrites the prior-close proxy with real Alpaca pre-market data where available.
    # Pre-market window: 04:00–09:28 ET. Falls back to proxy on any error.
    try:
        premarket_start = _et(session_date, time(4, 0)).isoformat()
        premarket_end = _et(session_date, time(9, 28)).isoformat()
        pm_bars = await executor.get_bars(
            [u["symbol"] for u in universe],
            premarket_start,
            premarket_end,
            timeframe="1Min",
            feed=feed,
            limit=200,
        )
        for item in universe:
            bars_today = pm_bars.get(item["symbol"], [])
            if bars_today:
                pm_last = Decimal(str(bars_today[-1]["c"]))
                pc = item["prior_close"]
                if pc > 0:
                    item["gap_pct"] = (pm_last - pc) / pc
        logger.info(
            "premarket_gaps_updated session=%s symbols_with_pm_data=%d",
            session_date,
            sum(1 for u in universe if pm_bars.get(u["symbol"])),
        )
    except Exception as exc:
        logger.warning("premarket_bar_fetch_failed err=%s — using prior-close gap proxy", exc)

    logger.info(
        "universe_built session=%s eligible=%d selected=%d",
        session_date,
        len([s for s in bar_data if len(bar_data[s]) >= 15]),
        len(universe),
    )
    return universe


async def _read_cached_baseline(
    symbols: list[str],
    session_date: date,
    feed: str,
) -> dict[str, dict[date, int]]:
    """Read cached opening volumes from orb_volume_baseline for the 14 sessions before session_date.

    Returns a dict of {symbol: {session_date: volume}} for sessions with cached data.
    Symbols without 14+ cached sessions are omitted — the caller fetches them from Alpaca.
    """
    cutoff = session_date - timedelta(days=35)
    async with _sessions() as db:
        rows = (
            (
                await db.execute(
                    text("""
                        SELECT symbol, session, opening_volume
                        FROM orb_volume_baseline
                        WHERE symbol = ANY(:syms)
                          AND feed = :feed
                          AND session >= :cutoff
                          AND session < :today
                        ORDER BY symbol, session
                    """),
                    {"syms": symbols, "feed": feed, "cutoff": cutoff, "today": session_date},
                )
            )
            .mappings()
            .all()
        )
    cached: dict[str, dict[date, int]] = {}
    for r in rows:
        sym = r["symbol"]
        if sym not in cached:
            cached[sym] = {}
        cached[sym][r["session"]] = int(r["opening_volume"])
    return cached


async def _write_baseline_cache(
    baseline_by_sym: dict[str, dict[date, int]],
    feed: str,
) -> None:
    """Persist newly fetched opening volumes to orb_volume_baseline for future sessions.

    Uses INSERT ... ON CONFLICT DO NOTHING — idempotent, safe to call multiple times.
    """
    if not baseline_by_sym:
        return
    rows = [
        {"symbol": sym, "session": d, "feed": feed, "opening_volume": vol, "source": "alpaca"}
        for sym, by_date in baseline_by_sym.items()
        for d, vol in by_date.items()
    ]
    if not rows:
        return
    try:
        async with _sessions.begin() as db:
            await db.execute(
                text("""
                    INSERT INTO orb_volume_baseline (symbol, session, feed, opening_volume, source)
                    SELECT unnest(:syms::text[]), unnest(:sessions::date[]),
                           unnest(:feeds::text[]), unnest(:vols::bigint[]),
                           unnest(:sources::text[])
                    ON CONFLICT (symbol, session, feed) DO NOTHING
                """),
                {
                    "syms":    [r["symbol"]  for r in rows],
                    "sessions":[r["session"] for r in rows],
                    "feeds":   [r["feed"]    for r in rows],
                    "vols":    [r["opening_volume"] for r in rows],
                    "sources": [r["source"]  for r in rows],
                },
            )
        logger.debug("or_baseline_cached rows=%d", len(rows))
    except Exception as exc:
        logger.warning("or_baseline_cache_write_error err=%s — trading continues", exc)


async def fetch_or_baseline(
    symbols: list[str],
    session_date: date,
    executor: Any,  # AlpacaExecutor at runtime; get_bars not on base Executor
    feed: str = "iex",
) -> dict[str, list[int]]:
    """Fetch 14 prior sessions of 09:30–09:35 opening volume per symbol.

    Two-layer approach:
      1. Read from orb_volume_baseline DB cache (populated by prior sessions).
      2. Fetch missing sessions from Alpaca bars API.
      3. Write newly fetched data back to cache for future use.

    This reduces pre-market Alpaca bar calls from 30+ to 0 once the cache
    is populated (after ~14 trading days). Falls back gracefully on any error.
    """
    end_dt = session_date.isoformat()
    start_dt = (session_date - timedelta(days=35)).isoformat()
    result: dict[str, list[int]] = {}

    # Layer 1: read DB cache
    try:
        cached = await _read_cached_baseline(symbols, session_date, feed)
    except Exception as exc:
        logger.warning("or_baseline_cache_read_error err=%s — fetching from Alpaca", exc)
        cached = {}

    # Symbols that already have 14+ cached sessions don't need Alpaca calls
    symbols_needing_fetch = [
        s for s in symbols
        if len(cached.get(s, {})) < 14
    ]
    symbols_from_cache = [s for s in symbols if s not in symbols_needing_fetch]
    if symbols_from_cache:
        logger.debug("or_baseline_cache_hit symbols=%d", len(symbols_from_cache))

    # Layer 2: fetch missing symbols from Alpaca
    newly_fetched: dict[str, dict[date, int]] = {}
    batch_size = 10
    for i in range(0, len(symbols_needing_fetch), batch_size):
        batch = symbols_needing_fetch[i : i + batch_size]
        try:
            bars = await executor.get_bars(
                batch,
                _et(datetime.strptime(start_dt, "%Y-%m-%d").date(), time(9, 30)).isoformat(),
                _et(datetime.strptime(end_dt, "%Y-%m-%d").date(), time(9, 35)).isoformat(),
                timeframe="1Min",
                feed=feed,
                limit=500,
            )
            for sym, sym_bars in bars.items():
                by_date: dict[date, int] = {}
                for b in sym_bars:
                    ts = datetime.fromisoformat(b["t"]).astimezone(ET)
                    if time(9, 30) <= ts.time() < time(9, 35):
                        d = ts.date()
                        by_date[d] = by_date.get(d, 0) + int(b["v"])
                # Merge with any cached data we already have for this symbol
                merged = {**cached.get(sym, {}), **by_date}
                newly_fetched[sym] = {d: v for d, v in merged.items() if d < session_date}
        except Exception as exc:
            logger.warning("or_baseline_fetch_error batch=%s err=%s", batch, exc)
        await asyncio.sleep(0.2)

    # Layer 3: write newly fetched data to cache for future sessions
    if newly_fetched:
        await _write_baseline_cache(newly_fetched, feed)

    # Build final result — need 14+ sessions to qualify
    for sym in symbols:
        if sym in symbols_from_cache:
            by_date = cached[sym]
        elif sym in newly_fetched:
            by_date = newly_fetched[sym]
        else:
            continue
        dates = sorted(d for d in by_date if d < session_date)
        if len(dates) >= 14:
            result[sym] = [by_date[d] for d in dates[-14:]]

    logger.info(
        "or_baseline_fetched session=%s symbols_with_baseline=%d cache_hits=%d alpaca_fetched=%d",
        session_date,
        len(result),
        len(symbols_from_cache),
        len(symbols_needing_fetch),
    )
    return result
