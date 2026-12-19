"""ORB universe building — pre-market scan fetch and universe construction.

Extracted from orb_worker.py. These functions fetch candidates from alt-agi,
apply filters, and collect opening range data. No session state dependency.
"""

from __future__ import annotations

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

DAILY_BARS_PAGE_LIMIT = 10000  # Alpaca max page size — one page per 100-symbol batch
BARS_SYMBOLS_PER_REQUEST = 100
BASELINE_SESSIONS = 14
BASELINE_MAX_LOOKBACK_WEEKDAYS = 25  # ~5 weeks; covers holidays and missing IEX days
STREAM_SYMBOL_CAP = 30  # IEX websocket limit
ETF_FLOOR_SYMBOLS = ("QQQ", "SPY")
STOCK_SLOTS = STREAM_SYMBOL_CAP - len(ETF_FLOOR_SYMBOLS)  # ETF floor slots are reserved
IEX_SHARE_MIN = Decimal("0.01")  # cap the IEX→full-market scale-up at 100×


def _daily_bars_end(session_date: date) -> str:
    """End timestamp that returns the prior session as the last daily bar.

    Daily bars are stamped 00:00 ET, so one minute before the session date's midnight
    excludes any partial bar for today. It also keeps a SIP query far older than the
    free plan's 15-minute restriction.
    """
    return (_et(session_date, time(0, 0)) - timedelta(minutes=1)).isoformat()


async def fetch_daily_bars(
    executor: Any,
    symbols: list[str],
    session_date: date,
    lookback_days: int,
    feed: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Split-adjusted daily bars ending at the prior session, 100 symbols per request.

    Defaults to ALTOGUARDA_ORB_DAILY_BARS_FEED (historical SIP — the full consolidated
    tape). Falls back to IEX if the SIP request is refused.
    """
    use_feed = feed or settings.ALTOGUARDA_ORB_DAILY_BARS_FEED
    start = (session_date - timedelta(days=lookback_days)).isoformat()
    end = _daily_bars_end(session_date)
    out: dict[str, list[dict[str, Any]]] = {}
    for i in range(0, len(symbols), BARS_SYMBOLS_PER_REQUEST):
        batch = symbols[i : i + BARS_SYMBOLS_PER_REQUEST]
        try:
            out.update(
                await executor.get_bars(
                    batch, start, end, timeframe="1Day", feed=use_feed,
                    limit=DAILY_BARS_PAGE_LIMIT, adjustment="split",
                )
            )
        except httpx.HTTPStatusError as exc:
            if use_feed == "sip" and exc.response.status_code in (401, 403, 422):
                logger.warning(
                    "daily_bars_sip_refused status=%d — falling back to iex for daily bars",
                    exc.response.status_code,
                )
                return await fetch_daily_bars(executor, symbols, session_date, lookback_days, "iex")
            logger.warning("daily_bars_fetch_error batch_start=%d err=%s", i, exc)
        except Exception as exc:  # noqa: BLE001 — per-batch best-effort; batch omitted, scan continues
            logger.warning("daily_bars_fetch_error batch_start=%d err=%s", i, exc)
    return out


def daily_bar_stats(bars: list[dict[str, Any]]) -> dict[str, Decimal] | None:
    """prior_close, atr14, adv_shares (20d), adv20 (20d dollar), gap_pct proxy. None if <15 bars."""
    if len(bars) < 15:
        return None

    class _Bar:
        __slots__ = ("high", "low", "close", "volume")

        def __init__(self, b: dict[str, Any]) -> None:
            self.high = Decimal(str(b["h"]))
            self.low = Decimal(str(b["l"]))
            self.close = Decimal(str(b["c"]))
            self.volume = int(b["v"])

    bar_objs = [_Bar(b) for b in bars]
    lookback = bar_objs[-20:]
    prev = bar_objs[-2].close
    return {
        "prior_close": bar_objs[-1].close,
        "atr14": alt_orb.atr14(bar_objs),
        "adv_shares": Decimal(sum(b.volume for b in lookback)) / Decimal(len(lookback)),
        "adv20": Decimal(sum(b.close * b.volume for b in lookback)) / Decimal(len(lookback)),
        "gap_pct": (bar_objs[-1].close - prev) / prev if prev > 0 else Decimal("0"),
    }


async def attach_iex_volume_share(
    universe: list[dict[str, Any]], session_date: date, executor: Any
) -> None:
    """Set u["iex_volume_share"] = IEX 20-day ADV / full-market 20-day ADV per symbol.

    Opening-range volume comes from the live IEX feed, which carries only a few percent
    of consolidated volume. Dividing IEX OR volume by this share estimates full-market
    OR volume for the liquidity cap. Symbols without data get no share (cap stays on
    raw IEX volume — conservative).

    A symbol with no IEX daily bars gets the universe median share instead of none:
    leaving it on raw IEX volume made its cap 30-50x too strict (e.g. 4 shares of PD on
    2026-12-07 against a ~600-share risk/notional budget).
    """
    syms = [u["symbol"] for u in universe if u.get("adv_shares")]
    if not syms:
        return
    iex_bars = await fetch_daily_bars(executor, syms, session_date, 45, feed="iex")
    for u in universe:
        bars = (iex_bars.get(u["symbol"]) or [])[-20:]
        full_adv = Decimal(str(u.get("adv_shares") or 0))
        if not bars or full_adv <= 0:
            continue
        iex_adv = Decimal(sum(int(b["v"]) for b in bars)) / Decimal(len(bars))
        if iex_adv <= 0:
            continue
        u["iex_volume_share"] = min(Decimal("1"), max(IEX_SHARE_MIN, iex_adv / full_adv))
    known = sorted(u["iex_volume_share"] for u in universe if u.get("iex_volume_share"))
    if not known:
        return
    median_share = known[len(known) // 2]
    for u in universe:
        if not u.get("iex_volume_share"):
            u["iex_volume_share"] = median_share
            logger.info("iex_volume_share_imputed symbol=%s share=%s (universe median)",
                        u.get("symbol"), median_share)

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
    sma_days: int = 20,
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

    try:
        sma_days = int(cfg["rules"].get("sector_sma_period_days", {}).get("value", sma_days))
    except (ValueError, TypeError):
        logger.warning("sector_sma_period_days_invalid — using default %d", sma_days)

    etf_symbols = list(set(_SECTOR_ETF_MAP.values()))
    start = (session_date - timedelta(days=sma_days * 2)).isoformat()  # extra buffer for holidays
    end = session_date.isoformat()

    try:
        bars = await executor.get_bars(etf_symbols, start, end)
    except Exception as exc:  # noqa: BLE001 — optional filter fails open (filter skipped)
        logger.warning("sector_sma_fetch_failed err=%s — skipping sector filter", exc)
        return {}

    result: dict[str, bool] = {}
    for sym in etf_symbols:
        sym_bars = sorted(
            [b for b in (bars.get(sym) or [])],
            key=lambda b: b.get("t", "") if isinstance(b, dict) else getattr(b, "timestamp", ""),
        )
        if len(sym_bars) < sma_days + 1:
            result[sym] = True  # insufficient data → allow (fail-open)
            continue
        recent = sym_bars[-sma_days - 1 :]  # last N+1 bars
        closes = [
            float(b.get("c", 0) if isinstance(b, dict) else getattr(b, "close", 0))
            for b in recent
        ]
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
    """Fetch pre-market scan candidates from alt-agi.

    Two-tier approach:
      1. /v1/premarket-scan — intelligence-processed candidates (PremktScanResult).
         This is alt-agi's curated output with catalyst scoring applied.
      2. /v1/market-data/gap-scanner — raw TradingView screener data with
         RULE_MANIFEST-aligned quality filters. Used when tier 1 is unavailable.

    Returns list of candidate dicts or empty list (→ ADV fallback). Always fails open.
    """
    if not getattr(settings, "ALT_AGI_PREMARKET_SCAN_ENABLED", True):
        return []
    agi_url = getattr(settings, "ALT_AGI_API_URL", "")
    agi_token = getattr(settings, "ALT_AGI_API_TOKEN", "")
    if not agi_url:
        logger.debug("premarket_scan: ALT_AGI_API_URL not configured")
        return []

    headers = {"Authorization": f"Bearer {agi_token}"} if agi_token else {}

    # Tier 1: intelligence-processed scan
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                f"{agi_url.rstrip('/')}/v1/premarket-scan",
                params={"session_date": session_date},
                headers=headers,
            )
        if resp.status_code == 200:
            data = resp.json()
            if data.get("available"):
                candidates = data.get("candidates", [])
                if candidates:
                    logger.info(
                        "premarket_scan: tier1 (intelligence) %d candidates",
                        len(candidates),
                    )
                    return list(candidates)
    except Exception as exc:  # noqa: BLE001 — alt-agi input fails open to tier 2
        logger.debug("premarket_scan: tier1 failed err=%s", exc)

    # Tier 2: raw gap scanner with RULE_MANIFEST filters
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                f"{agi_url.rstrip('/')}/v1/market-data/gap-scanner",
                params={
                    "min_gap_pct": float(
                        alt_orb.RULE_MANIFEST["premarket_gap_min_pct"][0] * 100
                    ),
                    "min_rvol": float(alt_orb.RULE_MANIFEST["rvol_threshold"][0]),
                    "min_price": float(alt_orb.RULE_MANIFEST["universe_price_min"][0]),
                    "min_volume": 300000,
                    "limit": 200,
                },
                headers=headers,
            )
        if resp.status_code == 200:
            data = resp.json()
            candidates = data.get("results", [])
            if candidates:
                logger.info(
                    "premarket_scan: tier2 (gap-scanner) %d candidates",
                    len(candidates),
                )
                return list(candidates)
    except Exception as exc:  # noqa: BLE001 — optional scanner fails open to ADV fallback
        logger.debug("premarket_scan: tier2 failed err=%s", exc)

    logger.debug("premarket_scan: both tiers unavailable — ADV fallback")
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
        try:
            stats = daily_bar_stats(bars)
            if stats is None:
                continue
            prior_close = stats["prior_close"]
            atr_val = stats["atr14"]
            adv_shares = stats["adv_shares"]
            adv_dollar = stats["adv20"]

            if (
                prior_close <= Decimal("5")
                or adv_shares < Decimal("1000000")
                or atr_val <= Decimal("0.50")
            ):
                continue

            a = asset_by_symbol.get(sym)
            if not a:
                continue

            gap_pct = stats["gap_pct"]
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
            logger.debug("universe_filter_skip symbol=%s err=%s", sym, exc, exc_info=True)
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

    # F7: process ALL common stocks, not capped at 500. One request per 100 symbols
    # (page size 10000 covers 45 days × 100 symbols), paced by the executor's limiter.
    syms = [a["symbol"] for a in common]
    bar_data = await fetch_daily_bars(executor, syms, session_date, 45)

    asset_by_symbol = {a["symbol"]: a for a in common}
    universe = _filter_assets_by_bars(syms, bar_data, asset_by_symbol)

    universe.sort(key=lambda x: x["adv20"], reverse=True)
    universe = universe[:STOCK_SLOTS]

    # Catalyst-first slot allocation: stocks with >= 2% gap from prior close get priority
    # slots (top 20). Remaining slots filled by ADV rank. Ensures high-catalyst names
    # are watched even if they don't rank by historical ADV.
    gap_min = alt_orb.RULE_MANIFEST["premarket_gap_min_pct"][0]
    gap_stocks = sorted(
        [u for u in universe if u.get("gap_pct", Decimal("0")) >= gap_min],
        key=lambda x: x["gap_pct"],
        reverse=True,
    )[:20]
    gap_syms = {u["symbol"] for u in gap_stocks}
    adv_slots = STOCK_SLOTS - len(gap_stocks)
    adv_stocks = [u for u in universe if u["symbol"] not in gap_syms][:adv_slots]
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
            limit=DAILY_BARS_PAGE_LIMIT,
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
    except Exception as exc:  # noqa: BLE001 — optional refinement; prior-close gap proxy kept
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
                    VALUES (:symbol, :session, :feed, :opening_volume, :source)
                    ON CONFLICT (symbol, session, feed) DO NOTHING
                """),
                rows,
            )
        logger.debug("or_baseline_cached rows=%d", len(rows))
    except Exception as exc:  # noqa: BLE001 — cache write is best-effort; trading continues
        logger.warning("or_baseline_cache_write_error err=%s — trading continues", exc)


def _previous_weekday(day: date) -> date:
    """The weekday before `day` (holidays are not skipped — they simply return no bars)."""
    day -= timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def _accumulate_opening_volume(
    bars: dict[str, Any],
    day: date,
    newly_fetched: dict[str, dict[date, int]],
    new_rows: dict[str, dict[date, int]],
) -> None:
    """Sum each symbol's 09:30–09:34 bar volume on `day` into newly_fetched / new_rows."""
    for sym, sym_bars in bars.items():
        vol = 0
        for b in sym_bars:
            ts = datetime.fromisoformat(str(b["t"]).replace("Z", "+00:00")).astimezone(ET)
            if ts.date() == day and time(9, 30) <= ts.time() < time(9, 35):
                vol += int(b["v"])
        if vol > 0 and sym in newly_fetched:
            newly_fetched[sym][day] = vol
            new_rows.setdefault(sym, {})[day] = vol


async def _fetch_baseline_day(
    executor: Any,
    day: date,
    need: list[str],
    feed: str,
    newly_fetched: dict[str, dict[date, int]],
    new_rows: dict[str, dict[date, int]],
) -> int:
    """Fetch the opening window on `day` for `need` in batches. Returns the request count."""
    requests = 0
    for i in range(0, len(need), BARS_SYMBOLS_PER_REQUEST):
        batch = need[i : i + BARS_SYMBOLS_PER_REQUEST]
        requests += 1
        try:
            bars = await executor.get_bars(
                batch,
                _et(day, time(9, 30)).isoformat(),
                _et(day, time(9, 34)).isoformat(),  # end is inclusive: bars 09:30–09:34
                timeframe="1Min",
                feed=feed,
                limit=DAILY_BARS_PAGE_LIMIT,
            )
        except Exception as exc:  # noqa: BLE001 — pre-market baseline is best-effort; day skipped
            logger.warning("or_baseline_fetch_error day=%s err=%s", day, exc)
            continue
        _accumulate_opening_volume(bars, day, newly_fetched, new_rows)
    return requests


def _assemble_baseline(
    symbols: list[str],
    symbols_from_cache: list[str],
    cached: dict[str, dict[date, int]],
    newly_fetched: dict[str, dict[date, int]],
    session_date: date,
) -> dict[str, list[int]]:
    """Last 14 prior-session volumes per symbol; symbols with fewer sessions are omitted."""
    result: dict[str, list[int]] = {}
    for sym in symbols:
        if sym in symbols_from_cache:
            by_date = cached[sym]
        elif sym in newly_fetched:
            by_date = newly_fetched[sym]
        else:
            continue
        dates = sorted(d for d in by_date if d < session_date)
        if len(dates) >= BASELINE_SESSIONS:
            result[sym] = [by_date[d] for d in dates[-BASELINE_SESSIONS:]]
    return result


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

    Alpaca requests are one per prior weekday per 100 symbols, each covering only
    09:30–09:34 (5 one-minute bars per symbol): ~16 requests on a cold cache instead
    of paging through every minute of 35 days. Zero once the cache is warm.
    Falls back gracefully on any error.
    """
    # Layer 1: read DB cache
    try:
        cached = await _read_cached_baseline(symbols, session_date, feed)
    except Exception as exc:  # noqa: BLE001 — cache is optional; falls back to Alpaca
        logger.warning("or_baseline_cache_read_error err=%s — fetching from Alpaca", exc)
        cached = {}

    # Symbols that already have 14+ cached sessions don't need Alpaca calls
    symbols_needing_fetch = [
        s for s in symbols
        if len(cached.get(s, {})) < BASELINE_SESSIONS
    ]
    symbols_from_cache = [s for s in symbols if s not in symbols_needing_fetch]
    if symbols_from_cache:
        logger.debug("or_baseline_cache_hit symbols=%d", len(symbols_from_cache))

    # Layer 2: walk back one weekday at a time, fetching only the opening window for
    # symbols still short of 14 sessions that lack that date. Holidays return no bars.
    newly_fetched: dict[str, dict[date, int]] = {
        s: {d: v for d, v in cached.get(s, {}).items() if d < session_date}
        for s in symbols_needing_fetch
    }
    new_rows: dict[str, dict[date, int]] = {}
    pending = set(symbols_needing_fetch)
    day = session_date
    requests = 0
    for _ in range(BASELINE_MAX_LOOKBACK_WEEKDAYS):
        if not pending:
            break
        day = _previous_weekday(day)
        need = sorted(s for s in pending if day not in newly_fetched[s])
        requests += await _fetch_baseline_day(executor, day, need, feed, newly_fetched, new_rows)
        pending = {s for s in pending if len(newly_fetched[s]) < BASELINE_SESSIONS}

    # Layer 3: write newly fetched data to cache for future sessions
    if new_rows:
        await _write_baseline_cache(new_rows, feed)

    # Build final result — need 14+ sessions to qualify
    result = _assemble_baseline(symbols, symbols_from_cache, cached, newly_fetched, session_date)

    logger.info(
        "or_baseline_fetched session=%s symbols_with_baseline=%d cache_hits=%d "
        "alpaca_fetched=%d requests=%d",
        session_date,
        len(result),
        len(symbols_from_cache),
        len(symbols_needing_fetch),
        requests,
    )
    return result
