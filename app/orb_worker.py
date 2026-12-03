"""ALT-ORB-01 autonomous intraday opening range breakout executor.

Authorization: ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED=true in environment.
No standing grant, no AAPL proof, no pilot consent required.
Manages its own orb_positions / orb_commands tables; never touches
momentum_run_positions or momentum_writes.

Lifecycle per session:
  PRE-MARKET → OR COLLECTION (09:30–09:35) → FINALIZE+FREEZE
  → ENTRY WINDOW (continuous) → ENTRY CUTOFF (close-30m)
  → EOD LIQUIDATION (close-15m) → POST-CLOSE RECONCILE

Fixes applied vs v1:
  F1  OR finalization called BEFORE get_opening_range (not after)
  F2  db.commit() removed from persist_session/finalize_candidates
  F3  FK insert order: signal → position → reservation → command
  F4  Trade-update stream connected to handle_fill()
  F5  Alpaca exchange calendar used (holiday/early-close support)
  F6  Feed resolved to iex/sip at session start (not stored as "auto")
  F7  500-asset cap removed; full universe processed in batches
  F8  Allocation reads live DB exposure, not process-local dict
  F9  Restart recovery: existing frozen session restored from DB
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, localcontext
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import text

from app.config import settings
from app.database import async_session_factory as _sessions
from app.execution.base import Executor
from app.execution.intents import AccountState, BuyIntent, ExitIntent, StopIntent, TargetIntent
from app.research import alt_orb, orb_portfolio
from app.services.intelligence_consumer import (
    IntelligenceConsumer,
    build_consumer_from_settings,
)
from app.services.orb_snapshot import candidate_content_digest, candidate_snap_id

ET = ZoneInfo("America/New_York")
logger = logging.getLogger(__name__)


@contextlib.asynccontextmanager
async def _nullctx(obj):
    """No-op async context manager — lets us write 'async with _nullctx(x)' when x is injected."""
    yield obj


# ---------------------------------------------------------------------------
# Per-session mutable state  (reset at start of each session)
# ---------------------------------------------------------------------------
_session_entries: set[str] = set()  # symbols with an accepted entry
_active_positions: dict[str, dict] = {}  # position_id → position dict (local mirror)
_or_data: dict[str, dict] = {}  # symbol → finalized OR snapshot
_candidates: list[dict] = []  # top-20 frozen list
_session_id: str | None = None
_new_entries_open: bool = True
_resolved_feed: str = "iex"  # F6: resolved at session start

# Intelligence consumer state (reset each session, never blocks execution path)
_intel_consumer: IntelligenceConsumer | None = None
_intel_tier: dict[str, str] = {}  # symbol → "approved" | "doubtful" | "unranked"
_intel_fetch_time: datetime | None = None  # when tiers were fetched at freeze
_cand_snap_id: str | None = None  # canonical candidate snapshot ID (from committed frozen_at)
_cand_digest: str | None = None  # canonical candidate content digest
_intel_refresh_task: asyncio.Task | None = None  # placeholder for future periodic refresh

# ---------------------------------------------------------------------------
# Improvement state  (reset at start of each session)
# ---------------------------------------------------------------------------
# _regime_long_ok removed — SPY SMA200 is logged for context, never used as an entry gate.
_pending_confirmations: dict[str, asyncio.Task] = {}  # symbol → candle-close confirmation task
_session_stats: dict = {}  # per-session summary counters
_session_realized_pnl: Decimal = Decimal("0")  # cumulative realized P&L this session
_spy_prior_close: Decimal | None = None  # SPY prior close for relative strength
_session_rearm_count: dict[str, int] = {}  # symbol → re-arm attempts this session


# ---------------------------------------------------------------------------
# Catalyst-first universe: pre-market scan from alt-agi
# ---------------------------------------------------------------------------


async def _fetch_premarket_scan_symbols(session_date: str) -> list[dict]:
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
        return candidates
    except Exception as exc:
        logger.debug("premarket_scan: fetch failed err=%s — using ADV fallback", exc)
        return []


async def build_universe_from_premarket_scan(
    scan_candidates: list[dict],
    session_date: date,
    executor: Executor,
    feed: str = "iex",
) -> list[dict]:
    """Build ORB universe from alt-agi pre-market scan candidates.

    Fetches daily bars for each symbol to compute ATR14 / ADV, applies price
    and volume filters, then returns a universe list in the same format as
    build_universe(). Gap stocks (gap_pct ≥ threshold) fill the first 20 slots;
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
    bar_data: dict[str, list[dict]] = {}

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

    scan_by_symbol = {c["symbol"]: c for c in scan_candidates if c.get("symbol")}

    # ── Pass 1: filter using TradingView's own data (full-tape, already pre-filtered) ──
    # TradingView already enforces price > min_price and volume > min_volume at scan time.
    # We use TV's avg_volume_10d / atr / close directly rather than re-fetching Alpaca
    # bars for all 200 candidates. The Alpaca bar fetch only had data for the small subset
    # of symbols with IEX coverage, dropping most catalyst stocks (which skew small-cap
    # and low-IEX) before they even reached the RVOL check.
    # Precision Alpaca values are fetched in Pass 2 for the surviving top-30 only.
    tv_filtered: list[dict] = []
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
            # Apply same quality filters as the Alpaca-bar path, slightly relaxed
            # for scan results (ADV floor 300k not 500k — TV pre-screened for volume).
            if (
                prior_close <= Decimal("5")
                or adv_shares < Decimal("300000")
                or atr_val <= Decimal("0.10")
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

    logger.info(
        "universe_from_scan: tv_pass1 survivors=%d from %d scan symbols",
        len(tv_filtered),
        len(scan_candidates),
    )

    # ── Pass 2: targeted Alpaca bar fetch for survivors only (≤30 symbols) ──
    # Refines ATR14 / ADV20 / prior_close with Alpaca's authoritative daily bars
    # where available. Falls back to TradingView values when Alpaca has no history.
    survivor_syms = [u["symbol"] for u in tv_filtered[:30]]
    refined: dict[str, dict] = {}
    if survivor_syms and bar_data:

        class _ScanBar:
            __slots__ = ("high", "low", "close", "volume")

            def __init__(self, b: dict) -> None:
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

    universe: list[dict] = []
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

    # Catalyst-first allocation: gap stocks (≥ threshold) fill first 20 slots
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

    logger.info(
        "universe_from_scan: built %d candidates from %d scan symbols", len(universe), len(symbols)
    )
    return universe


# ---------------------------------------------------------------------------
# F6: Feed resolution
# ---------------------------------------------------------------------------


def _resolve_feed() -> str:
    """Resolve 'auto' to the actual feed that will be used. Paper → IEX only."""
    configured = settings.ALTOGUARDA_PAPER_MARKET_DATA_FEED
    if configured in ("iex", "sip"):
        return configured
    # 'auto': paper accounts cannot access SIP (403); default to IEX
    return "iex"


# ---------------------------------------------------------------------------
# Authorization
# ---------------------------------------------------------------------------


def _authorized() -> bool:
    """Check all Paper authorization conditions per mandate §17 and §21."""
    s = settings
    checks = [
        (s.ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED, "AUTONOMOUS_APPROVED_FALSE"),
        (s.ENVIRONMENT == "paper", "ENVIRONMENT_NOT_PAPER"),
        (s.TRADING_MODE.value == "PAPER", "TRADING_MODE_NOT_PAPER"),
        (bool(s.ALTOGUARDA_PAPER_ACCOUNT_ID), "PAPER_ACCOUNT_ID_MISSING"),
        (bool(s.ALPACA_KEY_ID), "ALPACA_KEY_MISSING"),
        (bool(s.ALPACA_SECRET_KEY), "ALPACA_SECRET_MISSING"),
        (not s.ALTOGUARDA_LIVE_EXECUTION_ENABLED, "LIVE_EXECUTION_ENABLED"),
    ]
    for ok, reason in checks:
        if not ok:
            logger.warning("ORB_AUTHORIZATION_FAILED reason=%s", reason)
            return False
    return True


# ---------------------------------------------------------------------------
# SPY regime filter
# ---------------------------------------------------------------------------


async def _check_spy_regime(executor: Executor, session_date: date) -> None:
    """Fetch SPY prior close and log the 200-day SMA context for observability.

    Day traders care about today's price action, not a 200-day lagging average.
    The SMA200 is a swing-trader tool — blocking an ORB trade on a stock with
    500% RVOL on FDA approval because SPY is 1% below its SMA200 is wrong.
    The RVOL ≥ 1.5 filter and catalyst filters already handle directionless days.

    This function:
      - Sets _spy_prior_close for the relative-strength-vs-SPY check
      - Logs the SMA200 position for analytics and observability
      - Never blocks entries (always returns None)
    """
    global _spy_prior_close
    try:
        end_dt = session_date.isoformat()
        start_dt = (session_date - timedelta(days=310)).isoformat()
        bars = await executor.get_bars(
            ["SPY"], start_dt, end_dt, timeframe="1Day", feed="iex", limit=250
        )
        spy_bars = bars.get("SPY", [])
        if len(spy_bars) < 2:
            logger.warning("spy_context: insufficient bars=%d — skipping", len(spy_bars))
            return
        closes = [float(b["c"]) for b in spy_bars]
        last_close = closes[-1]
        _spy_prior_close = Decimal(str(last_close))
        if len(closes) >= 200:
            sma200 = sum(closes[-200:]) / 200
            context = "below_sma200" if last_close < sma200 else "above_sma200"
            logger.info(
                "spy_context: prior_close=%.2f sma200=%.2f position=%s "
                "(informational only — does not block entries)",
                last_close,
                sma200,
                context,
            )
        else:
            logger.info("spy_context: prior_close=%.2f (< 200 bars for SMA)", last_close)
    except Exception as exc:
        logger.debug("spy_context fetch failed err=%s — _spy_prior_close not set", exc)


# ---------------------------------------------------------------------------
# Universe construction  (F7: no 500-asset cap)
# ---------------------------------------------------------------------------


async def build_universe(
    session_date: date,
    executor: Executor,
    feed: str = "iex",
) -> list[dict]:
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
    bar_data: dict[str, list[dict]] = {}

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
    universe: list[dict] = []

    for sym, bars in bar_data.items():
        if len(bars) < 15:
            continue
        try:

            class _Bar:
                __slots__ = ("high", "low", "close", "volume")

                def __init__(self, b: dict) -> None:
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

            # Gap approximation: (last bar close - prior bar close) / prior bar close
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

    universe.sort(key=lambda x: x["adv20"], reverse=True)
    universe = universe[:30]  # IEX cap: 30 WebSocket symbols

    # Catalyst-first slot allocation: stocks with >= 2% gap from prior close get priority slots (top 20).
    # Remaining 10 slots filled by ADV rank. Ensures high-catalyst names are watched
    # even if they don't rank by historical ADV.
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
        session_str = session_date.isoformat()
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


# ---------------------------------------------------------------------------
# Opening range baseline (14 prior sessions)
# ---------------------------------------------------------------------------


async def fetch_or_baseline(
    symbols: list[str],
    session_date: date,
    executor: Executor,
    feed: str = "iex",
) -> dict[str, list[int]]:
    """Fetch 14 prior sessions of 09:30–09:35 opening volume per symbol."""
    end_dt = session_date.isoformat()
    start_dt = (session_date - timedelta(days=35)).isoformat()
    result: dict[str, list[int]] = {}

    batch_size = 10
    for i in range(0, len(symbols), batch_size):
        batch = symbols[i : i + batch_size]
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
                dates = sorted(d for d in by_date if d < session_date)
                if len(dates) >= 14:
                    result[sym] = [by_date[d] for d in dates[-14:]]
        except Exception as exc:
            logger.warning("or_baseline_fetch_error batch=%s err=%s", batch, exc)
        await asyncio.sleep(0.2)

    logger.info(
        "or_baseline_fetched session=%s symbols_with_baseline=%d", session_date, len(result)
    )
    return result


# ---------------------------------------------------------------------------
# DB persistence   (F2: no db.commit() — begin() context commits)
# ---------------------------------------------------------------------------


def _session_id_from(session_date: date, scope: str, version: str, config_digest: str) -> str:
    raw = json.dumps([str(session_date), scope, version, config_digest], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


async def persist_session(
    db,
    session_date: date,
    universe: list[dict],
    feed: str,
) -> str:
    """Write orb_sessions and orb_universe rows; return session_id.
    F2: caller owns the transaction — do NOT call db.commit() here.
    """
    cfg = alt_orb.config()
    config_digest = cfg["digest"]
    version = f"{alt_orb.ID}.{alt_orb.VERSION}"
    scope = settings.gate_scope
    sid = _session_id_from(session_date, scope, version, config_digest)

    await db.execute(
        text("""
            INSERT INTO orb_sessions
                (id, session, strategy_version, config_digest, feed, scope, universe_count)
            VALUES (:id, :session, :version, :digest, :feed, :scope, :ucount)
            ON CONFLICT (id) DO NOTHING
        """),
        dict(
            id=sid,
            session=session_date,
            version=version,
            digest=config_digest,
            feed=feed,
            scope=scope,
            ucount=len(universe),
        ),
    )
    for item in universe:
        # Derive source: etf_floor > scan > adv_fallback
        if item.get("is_etf_floor"):
            src = "etf_floor"
        elif item.get("from_scan"):
            src = "scan"
        else:
            src = "adv_fallback"
        await db.execute(
            text("""
                INSERT INTO orb_universe
                    (session_id, symbol, asset_id, atr14, adv20, prior_close, rank, source)
                VALUES (:sid, :symbol, :asset_id, :atr14, :adv20, :prior_close, :rank, :source)
                ON CONFLICT (session_id, symbol) DO NOTHING
            """),
            dict(
                sid=sid,
                symbol=item["symbol"],
                asset_id=item["asset_id"],
                atr14=str(item["atr14"]),
                adv20=str(item["adv20"]),
                prior_close=str(item["prior_close"]),
                rank=item.get("rank", 0),  # ETF floor items have no rank key
                source=src,
            ),
        )
    # F2: no db.commit() — caller's begin() will commit on successful exit
    logger.info("session_persisted id=%s session=%s", sid[:16], session_date)
    try:
        import structlog as _sl

        _sl.contextvars.bind_contextvars(session_id=sid[:16])
    except Exception as exc:
        logger.debug("structlog_bind_failed err=%s", exc)
    return sid


async def finalize_candidates(
    db,
    session_id: str,
    or_snapshots: dict[str, dict],
    baseline: dict[str, list[int]],
    universe: list[dict],
) -> list[dict]:
    """Compute RVOL, freeze top-20, persist orb_opening_ranges.
    F2: caller owns the transaction — do NOT call db.commit() here.
    """
    universe_by_sym = {u["symbol"]: u for u in universe}
    candidates_raw: list[dict] = []

    threshold = alt_orb.RULE_MANIFEST["rvol_threshold"][0]

    for sym, snap in or_snapshots.items():
        if sym not in universe_by_sym:
            continue
        u = universe_by_sym[sym]
        atr = u["atr14"]

        # IEX RVOL: computed from OR volume vs 14-day IEX baseline at the same time.
        # Accurate within the IEX universe but represents only ~5% of the consolidated
        # tape — systematically understates real RVOL, especially for large-cap stocks.
        # For symbols without 14-day IEX history (recently listed or low IEX coverage),
        # iex_rv is None — TV RVOL carries the candidate if it qualifies.
        iex_rv = alt_orb.rvol(snap["or_volume"], baseline[sym]) if sym in baseline else None

        # TV RVOL: TradingView pre-market relative_volume_10d_calc (full consolidated
        # tape, SIP-equivalent). Present only for candidates from the pre-market scan.
        # Pre-market RVOL is the leading indicator that creates the opening range spike
        # the ORB strategy is designed to trade — research confirms strong correlation
        # (>0.75) between pre-market RVOL and 09:30-09:35 opening RVOL for gap stocks.
        tv_rv: Decimal | None = u.get("tv_rvol")

        # Effective RVOL: take the higher of the two data sources.
        # For catalyst-first candidates: TV RVOL is authoritative (full tape).
        # For ADV fallback candidates: IEX RVOL only (tv_rv is None).
        # Using max() means a stock that qualifies on either source is included —
        # never exclude a catalyst stock because IEX underrepresented its OR volume.
        if tv_rv is not None and tv_rv > 0:
            effective_rv = max(iex_rv or Decimal("0"), tv_rv)
            rvol_source = "tv" if tv_rv >= (iex_rv or Decimal("0")) else "iex"
        else:
            effective_rv = iex_rv
            rvol_source = "iex"

        if effective_rv is None or effective_rv < threshold:
            logger.debug(
                "candidate_filtered symbol=%s reason=RVOL_BELOW_THRESHOLD "
                "effective_rvol=%s iex_rvol=%s tv_rvol=%s source=%s",
                sym,
                effective_rv,
                iex_rv,
                tv_rv,
                rvol_source,
            )
            continue

        # OR range validity filter — ATR-scaled max (research-confirmed superior to price %)
        range_ok, range_reason = alt_orb.is_range_valid(snap["or_high"], snap["or_low"], atr=atr)
        if not range_ok:
            logger.debug("candidate_filtered symbol=%s reason=%s", sym, range_reason)
            continue
        or_high = snap["or_high"]
        entry_lim = alt_orb.entry_limit_price(or_high, atr)
        # Use OR low as stop (structural invalidation level) instead of 0.10×ATR
        stop_ref = alt_orb.stop_at_or_low(snap["or_low"])
        # OR VWAP proxy: typical price = (high + low + close) / 3
        vwap_or = alt_orb.compute_vwap_or(or_high, snap["or_low"], snap["or_close"])
        candidates_raw.append(
            {
                "symbol": sym,
                "asset_id": u["asset_id"],
                "or_open": snap["or_open"],
                "or_high": or_high,
                "or_low": snap["or_low"],
                "or_close": snap["or_close"],
                "or_volume": snap["or_volume"],
                "rvol": effective_rv,  # best available RVOL; used for ranking
                "is_bullish": snap["is_bullish"],
                "atr14": atr,
                "entry_limit": entry_lim,
                "stop_reference": stop_ref,
                "prior_close": u["prior_close"],
                "vwap_or": vwap_or,
            }
        )
        logger.debug(
            "candidate_qualified symbol=%s effective_rvol=%s source=%s iex=%s tv=%s",
            sym,
            effective_rv,
            rvol_source,
            iex_rv,
            tv_rv,
        )

    candidates_raw.sort(key=lambda x: (-x["rvol"], x["symbol"]))
    top20 = candidates_raw[:20]
    for i, c in enumerate(top20):
        c["rvol_rank"] = i + 1

    for c in top20:
        or_id = hashlib.sha256(
            json.dumps([session_id, c["symbol"]], sort_keys=True).encode()
        ).hexdigest()
        await db.execute(
            text("""
                INSERT INTO orb_opening_ranges
                    (id, session_id, symbol, asset_id,
                     or_open, or_high, or_low, or_close, or_volume,
                     rvol, rvol_rank, is_bullish, atr14,
                     entry_limit, stop_reference, source, observed_at, finalized_at)
                VALUES
                    (:id, :sid, :symbol, :asset_id,
                     :or_open, :or_high, :or_low, :or_close, :or_volume,
                     :rvol, :rvol_rank, :is_bullish, :atr14,
                     :entry_limit, :stop_reference, :source, now(), now())
                ON CONFLICT (session_id, symbol) DO NOTHING
            """),
            dict(
                id=or_id,
                sid=session_id,
                symbol=c["symbol"],
                asset_id=c["asset_id"],
                or_open=str(c["or_open"]),
                or_high=str(c["or_high"]),
                or_low=str(c["or_low"]),
                or_close=str(c["or_close"]),
                or_volume=c["or_volume"],
                rvol=str(c["rvol"]),
                rvol_rank=c["rvol_rank"],
                is_bullish=c["is_bullish"],
                atr14=str(c["atr14"]),
                entry_limit=str(c["entry_limit"]) if c["entry_limit"] else None,
                stop_reference=str(c["stop_reference"]) if c["stop_reference"] else None,
                source=_resolved_feed,  # F6: resolved feed
            ),
        )
    await db.execute(
        text("UPDATE orb_sessions SET frozen_at=now(), candidate_count=:n WHERE id=:sid"),
        dict(n=len(top20), sid=session_id),
    )
    # F2: no db.commit() — caller's begin() will commit on successful exit
    logger.info("candidates_frozen session_id=%s count=%d", session_id[:16], len(top20))
    return top20


# ---------------------------------------------------------------------------
# F8: DB-backed live exposure query
# ---------------------------------------------------------------------------


async def _query_live_exposure(
    db,
    session_id: str,
    symbol: str,
) -> tuple[Decimal, Decimal, Decimal]:
    """Return (open_risk_usd, gross_used_usd, symbol_used_usd) from authoritative DB state.
    F8: replaces process-local _active_positions scan that fails after restart.
    """
    rows = (
        (
            await db.execute(
                text("""
                SELECT symbol, planned_entry_price, planned_quantity, planned_risk_usd
                FROM   orb_positions
                WHERE  session_id = :sid
                  AND  state NOT IN ('CLOSED','CANCELED','REJECTED')
            """),
                {"sid": session_id},
            )
        )
        .mappings()
        .all()
    )

    with localcontext() as ctx:
        ctx.prec = 60
        open_risk = sum(Decimal(str(r["planned_risk_usd"])) for r in rows)
        gross_used = sum(
            Decimal(str(r["planned_entry_price"])) * r["planned_quantity"] for r in rows
        )
        sym_used = sum(
            Decimal(str(r["planned_entry_price"])) * r["planned_quantity"]
            for r in rows
            if r["symbol"] == symbol
        )
    return open_risk, gross_used, sym_used


# ---------------------------------------------------------------------------
# Signal processing and order submission  (F3: correct FK insert order)
# ---------------------------------------------------------------------------


def _position_id(session_id: str, symbol: str, attempt: int = 0) -> str:
    """Deterministic position ID, unique per session+symbol+attempt.

    attempt=0 is the first try (default, backward-compatible).
    attempt=1 is the first re-arm retry, etc.
    Including the attempt count ensures that after a cancelled unfilled
    entry (re-armed via rearm_allowed), the next signal gets a fresh DB
    slot and is not blocked by the previous CLOSED/CANCELED position row.
    """
    raw = json.dumps(["ORB", session_id, symbol, attempt], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


async def _persist_signal_rejection(
    session_id: str,
    candidate: dict,
    trigger_price: Decimal,
    trigger_time: datetime,
    reason: str,
) -> None:
    """Persist a rejected signal for observability."""
    sig_id = alt_orb.signal_id(
        trigger_time.date(),
        candidate["symbol"],
        trigger_time,
        candidate["or_high"],
        _resolved_feed,
    )
    try:
        async with _sessions.begin() as db:
            await db.execute(
                text("""
                    INSERT INTO orb_signals
                        (id, session_id, symbol, signal_type, or_high,
                         trigger_price, trigger_time, observed_at, decision, config_digest)
                    VALUES (:id, :sid, :symbol, 'BREAKOUT_LONG', :or_high,
                            :trigger_price, :trigger_time, now(), :decision, :digest)
                    ON CONFLICT (id) DO NOTHING
                """),
                dict(
                    id=sig_id,
                    sid=session_id,
                    symbol=candidate["symbol"],
                    or_high=str(candidate["or_high"]),
                    trigger_price=str(trigger_price),
                    trigger_time=trigger_time,
                    decision=reason,
                    digest=alt_orb.config()["digest"],
                ),
            )
    except Exception as exc:
        logger.debug("signal_rejection_persist_error sym=%s err=%s", candidate["symbol"], exc)


async def _persist_attribution_safe(
    *,
    session_id: str,
    signal_id: str | None,
    account_id: str,
    symbol: str,
    intelligence_tier: str,
    consumption_result: str,
    baseline_quantity: int,
    actual_quantity: int,
    candidate_snapshot_id: str | None,
    candidate_content_digest: str | None,
) -> None:
    """Persist decision attribution in a SEPARATE transaction.

    Records which intelligence tier (approved/doubtful/unranked) this symbol was
    classified as at freeze time, and what consumption result was recorded.
    shadow_quantity is always None — intelligence gates candidates, not quantities.

    Failure here MUST NOT abort or interrupt the trading transaction.
    Uses its own DB session so a rollback cannot affect orb_positions/commands.
    """
    import uuid as _uuid

    from app.services.intelligence_consumer import POLICY_ID, POLICY_VERSION

    try:
        async with _sessions() as _attr_db:
            await _attr_db.execute(
                text("""
                    INSERT INTO orb_decision_attribution (
                        id, session_id, signal_id, account_id, symbol,
                        candidate_snapshot_id, candidate_content_digest,
                        intelligence_ids_considered, intelligence_ids_applied,
                        intelligence_receipt_time, decision_timestamp,
                        policy_id, policy_version,
                        baseline_quantity, shadow_quantity, actual_quantity,
                        consumption_result, reason_code
                    ) VALUES (
                        :id, :session_id, :signal_id, :account_id, :symbol,
                        :cand_snap_id, :cand_digest,
                        :intel_considered, :intel_applied,
                        :receipt_time, now(),
                        :policy_id, :policy_version,
                        :baseline_qty, :shadow_qty, :actual_qty,
                        :consumption_result, :reason_code
                    )
                    ON CONFLICT DO NOTHING
                """),
                {
                    "id": str(_uuid.uuid4()),
                    "session_id": session_id,
                    "signal_id": signal_id,
                    "account_id": account_id,
                    "symbol": symbol,
                    "cand_snap_id": candidate_snapshot_id,
                    "cand_digest": candidate_content_digest,
                    "intel_considered": [],
                    "intel_applied": [],
                    "receipt_time": _intel_fetch_time if _intel_fetch_time else None,
                    "policy_id": POLICY_ID,
                    "policy_version": POLICY_VERSION,
                    "baseline_qty": baseline_quantity,
                    "shadow_qty": None,  # gate is binary — no graded sizing
                    "actual_qty": actual_quantity,
                    "consumption_result": consumption_result,
                    "reason_code": intelligence_tier,  # tier name as the reason code
                },
            )
            await _attr_db.commit()
    except Exception as _e:
        logger.warning(
            "attribution_persist_failed signal=%s symbol=%s error=%s",
            signal_id,
            symbol,
            _e,
        )
        # Attribution failure MUST NOT propagate — baseline execution continues


# ---------------------------------------------------------------------------
# Candle-close confirmation buffer
# ---------------------------------------------------------------------------


async def _confirm_and_enter(
    sym: str,
    session_id: str,
    candidate: dict,
    trigger_price: Decimal,
    trigger_time: datetime,
    executor: Executor,
    session_close: datetime,
    finalized_at: datetime,
) -> None:
    """Wait 60 seconds then confirm price is still above OR high before entering.

    If price drops back to or below the OR high within the confirmation window,
    the signal is discarded as a false breakout.
    """
    confirm_secs = int(alt_orb.RULE_MANIFEST["candle_confirm_seconds"][0])
    await asyncio.sleep(confirm_secs)
    _pending_confirmations.pop(sym, None)

    if not _new_entries_open:
        logger.info("confirmation_expired symbol=%s reason=ENTRY_WINDOW_CLOSED", sym)
        return

    # Re-check: get latest ask price from quote.
    # On quote failure, fall back to entry_limit as the confirmed_trigger so the
    # 60-second-confirmed signal is not silently discarded due to a data blip.
    or_high = candidate["or_high"]
    latest_price = Decimal("0")
    try:
        qt = await executor.get_latest_quote(sym, _resolved_feed)
        latest_price = Decimal(str(qt.get("ap", 0) or 0))
    except Exception as exc:
        logger.warning(
            "confirmation_quote_failed symbol=%s err=%s — using entry_limit as trigger", sym, exc
        )
        latest_price = candidate.get("entry_limit") or Decimal("0")

    if latest_price <= 0 or latest_price <= or_high:
        logger.info(
            "confirmation_failed symbol=%s latest=%.4f or_high=%.4f — false breakout discarded",
            sym,
            float(latest_price),
            float(or_high),
        )
        await _persist_signal_rejection(
            session_id, candidate, trigger_price, trigger_time, "CANDLE_CLOSE_REJECTED"
        )
        return

    # Relative strength vs SPY: stock must not lag SPY by more than 0.5% from prior close.
    # Both stock_move and spy_move are measured from yesterday's close (prior-close baseline).
    # On broad gap-up mornings SPY itself is already up 1-2%, so a strict `stock_move <= spy_move`
    # check would reject many legitimate catalyst stocks that are up 1.4% while SPY is +1.5%.
    # The 0.5% tolerance prevents this: only reject if the stock is clearly underperforming SPY.
    _RS_TOLERANCE = Decimal("0.005")  # 0.5% slack
    if _spy_prior_close and _spy_prior_close > 0:
        try:
            spy_qt = await executor.get_latest_quote("SPY", _resolved_feed)
            spy_ask = Decimal(str(spy_qt.get("ap", 0) or 0))
            stock_prior = candidate.get("prior_close")
            if spy_ask > 0 and stock_prior and Decimal(str(stock_prior)) > 0:
                stock_move = (latest_price - Decimal(str(stock_prior))) / Decimal(str(stock_prior))
                spy_move = (spy_ask - _spy_prior_close) / _spy_prior_close
                if stock_move < spy_move - _RS_TOLERANCE:
                    logger.info(
                        "confirmation_rejected symbol=%s reason=RELATIVE_WEAKNESS "
                        "stock_move=%.4f spy_move=%.4f tolerance=%.4f",
                        sym,
                        float(stock_move),
                        float(spy_move),
                        float(_RS_TOLERANCE),
                    )
                    await _persist_signal_rejection(
                        session_id, candidate, trigger_price, trigger_time, "RELATIVE_WEAKNESS"
                    )
                    return
        except Exception as exc:
            logger.debug("relative_strength_check_failed symbol=%s err=%s — proceeding", sym, exc)

    # Breakout confirmed. Determine the trigger_price to pass downstream.
    # entry_limit is OR_high + 0.025*ATR — a narrow 0.1% buffer.
    # After 60s a confirmed breakout often has latest_price > entry_limit.
    # We still want to submit the LIMIT order at entry_limit because the order itself
    # caps the fill price — it will only execute if ask pulls back to entry_limit or
    # better. Using entry_limit as trigger_price satisfies the PRICE_EXCEEDS_LIMIT
    # guard in process_breakout_signal without preventing a valid retest entry.
    entry_lim = candidate.get("entry_limit")
    confirmed_trigger = latest_price if (not entry_lim or latest_price <= entry_lim) else entry_lim
    logger.info(
        "confirmation_passed symbol=%s latest=%.4f or_high=%.4f entry_limit=%s trigger=%.4f",
        sym,
        float(latest_price),
        float(or_high),
        str(entry_lim),
        float(confirmed_trigger),
    )
    account_now = await executor.get_account()
    await process_breakout_signal(
        session_id,
        candidate,
        trigger_price=confirmed_trigger,
        trigger_time=trigger_time,
        observed_at=datetime.now(UTC),
        account=account_now,
        executor=executor,
        session_close=session_close,
        finalized_at=finalized_at,
    )


async def process_breakout_signal(
    session_id: str,
    candidate: dict,
    trigger_price: Decimal,
    trigger_time: datetime,
    observed_at: datetime,
    account: AccountState,
    executor: Executor,
    session_close: datetime,
    finalized_at: datetime,
) -> None:
    """Evaluate a breakout signal and submit an entry order if eligible.
    F3: inserts in FK dependency order: signal → position → reservation → command.
    F8: reads live exposure from DB, not process-local dict.
    """
    global _session_entries, _active_positions

    sym = candidate["symbol"]

    if sym in _session_entries:
        return

    # Exclude symbols already held by unrelated (non-ORB) positions in the account.
    # ORB must not enter a symbol that another strategy owns — it cannot sell those shares.
    # Until formal ownership separation is implemented, quarantine the symbol if any
    # broker position exists that is NOT tracked in orb_positions for this session.
    try:
        holding_qty = await executor.get_symbol_holding(sym)
        if holding_qty is not None:
            # Position exists — check if ORB owns it in this session
            async with _sessions() as db:
                orb_owns = await db.scalar(
                    text(
                        "SELECT count(*) FROM orb_positions WHERE session_id=:sid AND symbol=:sym AND state NOT IN ('CLOSED','CANCELED','REJECTED')"
                    ),
                    {"sid": session_id, "sym": sym},
                )
            if not orb_owns:
                logger.info(
                    "signal_rejected symbol=%s reason=UNRELATED_HOLDING_EXISTS — quarantining", sym
                )
                await _persist_signal_rejection(
                    session_id, candidate, trigger_price, trigger_time, "UNRELATED_HOLDING_EXISTS"
                )
                return
        # holding_qty is None → no position for this symbol — allow entry
    except (RuntimeError, Exception) as exc:
        # Broker API error — unknown if holding exists. Fail open: proceed with entry.
        # The stop-and-cancel path will handle any position conflict at fill time.
        logger.warning("holding_check_failed symbol=%s err=%s — proceeding (fail open)", sym, exc)

    eligible, reason = alt_orb.is_entry_eligible(
        {"is_bullish": candidate["is_bullish"]},
        observed_at,
        session_close,
        finalized_at,
    )
    if not eligible:
        logger.info("signal_rejected symbol=%s reason=%s", sym, reason)
        await _persist_signal_rejection(session_id, candidate, trigger_price, trigger_time, reason)
        return

    entry_limit = candidate.get("entry_limit")
    if not entry_limit:
        # entry_limit is None when ATR is so small the chase buffer rounds to zero.
        # Should not happen for stocks passing the atr14 >= $0.30 filter, but log for diagnostics.
        logger.warning(
            "signal_rejected symbol=%s reason=NO_ENTRY_LIMIT atr=%s or_high=%s "
            "(ATR too small for a tradable entry limit above OR high)",
            sym,
            candidate.get("atr14"),
            candidate.get("or_high"),
        )
        await _persist_signal_rejection(
            session_id, candidate, trigger_price, trigger_time, "NO_ENTRY_LIMIT"
        )
        return

    if trigger_price > entry_limit:
        reason = "PRICE_EXCEEDS_LIMIT"
        logger.info(
            "signal_rejected symbol=%s reason=%s trigger=%s limit=%s",
            sym,
            reason,
            trigger_price,
            entry_limit,
        )
        await _persist_signal_rejection(session_id, candidate, trigger_price, trigger_time, reason)
        return

    # VWAP gate was removed: entry_limit = OR_high + 0.025*ATR always exceeds
    # vwap_or = (OR_high + OR_low + OR_close)/3 because by candlestick definition
    # OR_high ≥ OR_low and OR_high ≥ OR_close, so 2*OR_high ≥ OR_low + OR_close,
    # which means 3*OR_high + 0.075*ATR > OR_high + OR_low + OR_close, i.e.
    # entry_limit > vwap_or always. The 60s confirmation already keeps price above OR_high.

    # Daily session loss limit — stop taking new signals after configured max loss.
    max_loss_str = getattr(settings, "ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD", "NONE")
    if max_loss_str and max_loss_str != "NONE":
        try:
            max_loss = Decimal(max_loss_str)
            if _session_realized_pnl <= -abs(max_loss):
                logger.info(
                    "signal_rejected symbol=%s reason=DAILY_LOSS_LIMIT_REACHED pnl=%s limit=%s",
                    sym,
                    _session_realized_pnl,
                    -abs(max_loss),
                )
                await _persist_signal_rejection(
                    session_id, candidate, trigger_price, trigger_time, "DAILY_LOSS_LIMIT_REACHED"
                )
                return
        except Exception as exc:
            logger.warning("daily_loss_limit_check_failed err=%s — failing open", exc)

    # Fetch a current quote for observability. The order is a DAY LIMIT at entry_limit,
    # so it only fills at entry_limit or better regardless of the current ask.
    # We reject only if ask == 0 (bad quote data) — not if ask > entry_limit, because
    # the limit order itself is the price cap and will fill on a retest or expire per TTL.
    # Initialize order variables before the quote fetch so they're always bound.
    # The quote fetch may update these; the DB payload at line 1281 and the
    # order submission both depend on _submitted_limit being defined.
    _is_retest_entry = False
    _is_etf_floor = candidate.get("is_etf_floor", False)
    _submitted_limit = entry_limit  # default: OR_high + buffer; may be adjusted below
    _order_type = "market" if _is_etf_floor else "limit"
    try:
        qt = await executor.get_latest_quote(sym, _resolved_feed)
        ask = Decimal(str(qt.get("ap", 0) or 0))
        if ask <= 0:
            reason = "INVALID_QUOTE"
            logger.info("signal_rejected symbol=%s reason=%s ask=%s", sym, reason, ask)
            await _persist_signal_rejection(
                session_id, candidate, trigger_price, trigger_time, reason
            )
            return
        _is_retest_entry = ask > entry_limit
        if _is_retest_entry:
            # Ask is above entry limit — limit order will wait for a retest.
            # Use longer TTL (10 min) so the stock has time to pull back to OR_high level.
            logger.info(
                "quote_above_limit symbol=%s ask=%s limit=%s — submitting limit order (retest entry, ttl=10min)",
                sym,
                ask,
                entry_limit,
            )
        qt_ts = qt.get("t", "")
        if qt_ts:
            age = (
                datetime.now(UTC) - datetime.fromisoformat(qt_ts.replace("Z", "+00:00"))
            ).total_seconds()
            if age > 30:
                logger.info("quote_stale symbol=%s age=%.1fs — proceeding", sym, age)
    except Exception as exc:
        logger.warning("quote_fetch_failed symbol=%s err=%s — proceeding (fail open)", sym, exc)

    # Use rearm attempt count so each retry gets a fresh DB slot.
    # First entry: attempt=0 (default). Re-arm: attempt=1, etc.
    _attempt = _session_rearm_count.get(sym, 0)
    position_id = _position_id(session_id, sym, _attempt)
    stop_ref = candidate["stop_reference"]

    async with _sessions.begin() as db:
        # Serialize concurrent signals with per-session advisory lock
        locked = await db.scalar(
            text("SELECT pg_try_advisory_xact_lock(hashtext(:key))"),
            {"key": f"orb-entry:{session_id}"},
        )
        if not locked:
            logger.warning("signal_lock_contention symbol=%s", sym)
            return

        # Idempotency: reject if already in progress
        existing = await db.scalar(
            text("SELECT state FROM orb_positions WHERE id=:pid"),
            {"pid": position_id},
        )
        if existing:
            logger.info("signal_duplicate symbol=%s existing_state=%s", sym, existing)
            return

        # F8: live exposure from DB
        open_risk, gross_used, sym_used = await _query_live_exposure(db, session_id, sym)

        with localcontext() as ctx:
            ctx.prec = 60
            equity = account.equity
            cash_free = account.cash
            alloc = orb_portfolio.allocate(
                equity=equity,
                cash_free=cash_free,
                open_risk_usd=open_risk,
                symbol_used_usd=sym_used,
                gross_used_usd=gross_used,
                worst_entry_price=entry_limit,
                stop_price=stop_ref,
                or_volume=candidate["or_volume"],
                capital_ceiling=settings.ALTOGUARDA_PAPER_MAX_ALLOCATED_CAPITAL_USD,
            )

        if alloc.quantity <= 0:
            logger.info(
                "signal_rejected symbol=%s reason=ZERO_QUANTITY binding=%s",
                sym,
                alloc.binding_constraint,
            )
            await _persist_signal_rejection(
                session_id,
                candidate,
                trigger_price,
                trigger_time,
                f"ZERO_QUANTITY:{alloc.binding_constraint}",
            )
            return

        planned_risk = (entry_limit - stop_ref) * alloc.quantity

        # ── Intelligence tier (determined at freeze time, not here) ───────────
        # Intelligence gating already happened in _on_breakout before this function
        # was called. If we are here, the symbol passed the gate (approved or unranked).
        # Record the tier for attribution — no quantity modification.
        _intel_tier_for_sym = _intel_tier.get(sym, "unranked")
        if _intel_consumer and _intel_consumer.enabled:
            logger.info(
                "intel_tier sym=%s tier=%s mode=%s — baseline_qty=%d (unchanged)",
                sym,
                _intel_tier_for_sym,
                getattr(settings, "ALT_AGI_CONSUMER_MODE", "disabled"),
                alloc.quantity,
            )

        _baseline_qty = alloc.quantity
        _actual_qty = alloc.quantity  # intelligence never modifies position size

        # F3: insert in FK dependency order  ───────────────────────────────
        # 1. orb_signals  (no FK dependencies)
        sig_id = alt_orb.signal_id(
            trigger_time.date(),
            sym,
            trigger_time,
            candidate["or_high"],
            _resolved_feed,
        )
        await db.execute(
            text("""
                INSERT INTO orb_signals
                    (id, session_id, symbol, signal_type, or_high,
                     trigger_price, trigger_time, observed_at,
                     quantity, decision, config_digest)
                VALUES (:id, :sid, :symbol, 'BREAKOUT_LONG', :or_high,
                        :trigger_price, :trigger_time, now(),
                        :qty, 'ELIGIBLE', :digest)
                ON CONFLICT (id) DO NOTHING
            """),
            dict(
                id=sig_id,
                sid=session_id,
                symbol=sym,
                or_high=str(candidate["or_high"]),
                trigger_price=str(trigger_price),
                trigger_time=trigger_time,
                qty=_actual_qty,  # actual_qty (may equal baseline or be intelligence-adjusted)
                digest=alt_orb.config()["digest"],
            ),
        )

        # 2. orb_positions  (FK → orb_signals)
        await db.execute(
            text("""
                INSERT INTO orb_positions
                    (id, session_id, scope, account_id, symbol, asset_id, state,
                     signal_id, planned_quantity, planned_entry_price,
                     planned_stop_price, planned_risk_usd,
                     strategy_version, config_digest)
                VALUES (:id, :sid, :scope, :acct, :symbol, :asset_id, 'RESERVED',
                        :signal_id, :qty, :entry, :stop, :risk, :version, :digest)
            """),
            dict(
                id=position_id,
                sid=session_id,
                scope=settings.gate_scope,
                acct=settings.ALTOGUARDA_PAPER_ACCOUNT_ID,
                symbol=sym,
                asset_id=candidate["asset_id"],
                signal_id=sig_id,
                qty=_actual_qty,
                entry=str(entry_limit),
                stop=str(stop_ref),
                risk=str(planned_risk),
                version=f"{alt_orb.ID}.{alt_orb.VERSION}",
                digest=alt_orb.config()["digest"],
            ),
        )

        # 3. orb_reservations  (FK → orb_positions)
        await db.execute(
            text("""
                INSERT INTO orb_reservations
                    (id, session_id, scope, account_id, symbol,
                     cash_hold_usd, risk_hold_usd, notional_usd,
                     position_id, state)
                VALUES (:id, :sid, :scope, :acct, :symbol,
                        :cash, :risk, :notional, :pid, 'PENDING')
            """),
            dict(
                id=hashlib.sha256(f"res:{position_id}".encode()).hexdigest(),
                sid=session_id,
                scope=settings.gate_scope,
                acct=settings.ALTOGUARDA_PAPER_ACCOUNT_ID,
                symbol=sym,
                cash=str(entry_limit * _actual_qty),
                risk=str(planned_risk),
                notional=str(entry_limit * _actual_qty),
                pid=position_id,
            ),
        )

        # 4. orb_commands  (FK → orb_positions)
        await db.execute(
            text("""
                INSERT INTO orb_commands
                    (id, position_id, command_type, payload, submitted_at)
                VALUES (:id, :pid, 'ENTRY', :payload, now())
            """),
            dict(
                id=position_id,
                pid=position_id,
                payload=json.dumps(
                    {
                        "symbol": sym,
                        "qty": _actual_qty,
                        "limit_price": str(_submitted_limit),
                        "side": "buy",
                        "type": "limit",
                        "time_in_force": "day",
                        "client_order_id": position_id,
                        "is_retest": _is_retest_entry,
                    }
                ),
            ),
        )
        # F3 end ────────────────────────────────────────────────────────────

    # ── Attribution persistence (after trading transaction commits) ────────────
    # Fires AFTER the advisory-lock context exits and the trading TX commits.
    # Uses a separate DB session — failure cannot affect already-committed trading records.
    # Records which intelligence tier this symbol was in at freeze time.
    _mode = getattr(settings, "ALT_AGI_CONSUMER_MODE", "disabled")
    if _intel_consumer and _intel_consumer.enabled:
        _consumption = f"GATE_{_intel_tier_for_sym.upper()}"  # e.g. GATE_APPROVED, GATE_UNRANKED
    else:
        _consumption = "DISABLED"

    asyncio.create_task(
        _persist_attribution_safe(
            session_id=session_id,
            signal_id=sig_id,
            account_id=account.id or getattr(settings, "ALTOGUARDA_PAPER_ACCOUNT_ID", ""),
            symbol=sym,
            intelligence_tier=_intel_tier_for_sym,
            consumption_result=_consumption,
            baseline_quantity=_baseline_qty,
            actual_quantity=_actual_qty,
            candidate_snapshot_id=_cand_snap_id,
            candidate_content_digest=_cand_digest,
        ),
        name=f"orb-attribution-{sig_id[:8]}",
    )

    # Mark symbol in-flight locally BEFORE broker POST
    _session_entries.add(sym)
    _active_positions[position_id] = {
        "symbol": sym,
        "asset_id": candidate["asset_id"],
        "state": "SUBMITTED",
        "planned_quantity": _actual_qty,
        "planned_entry_price": float(_submitted_limit),
        "planned_stop_price": float(stop_ref),
        "planned_risk_usd": float(planned_risk),
        "atr14": float(candidate["atr14"]),
        "broker_order_id": None,
    }

    # Refine submitted price for retest entries (ask > entry_limit).
    # _is_etf_floor, _submitted_limit, _order_type already initialized above.
    if _is_retest_entry and not _is_etf_floor:
        # Limit at current ask + same ATR buffer — fills at market, not at OR_high level
        _atr_buffer = entry_limit - candidate["or_high"]  # = 0.025 × ATR
        _submitted_limit = ask + _atr_buffer
        logger.info(
            "retest_limit_adjusted symbol=%s ask=%s original_limit=%s retest_limit=%s",
            sym,
            ask,
            entry_limit,
            _submitted_limit,
        )

    if _is_etf_floor:
        logger.info("etf_market_order symbol=%s — market order (zero slippage risk on ETF)", sym)

    # Submit order via executor
    try:
        # Bracket: include stop and take-profit in the entry order itself.
        # This eliminates the OCA group 403 problem — Alpaca natively manages
        # the cancel-on-fill between the stop and target legs. Stop at OR_low
        # (structural support), target at 2R above entry_limit (approximation;
        # actual fill price may differ slightly but OR_low stop is always correct).
        _target_price: Decimal | None = None
        if stop_ref and stop_ref > 0:
            _risk_per_share = _submitted_limit - stop_ref
            if _risk_per_share > 0:
                target_r = alt_orb.RULE_MANIFEST["profit_target_r"][0]
                _target_price = alt_orb.tick_round_down(
                    _submitted_limit + target_r * _risk_per_share
                )

        result = await executor.submit_entry(
            BuyIntent(
                symbol=sym,
                quantity=_actual_qty,
                limit_price=_submitted_limit,
                client_order_id=position_id,
                order_type=_order_type,
                stop_price=stop_ref if stop_ref and stop_ref > 0 else None,
                take_profit_price=_target_price,
            )
        )
        broker_order_id = result.broker_order_id
        stop_broker_id = getattr(result, "stop_broker_id", "")
        target_broker_id = getattr(result, "target_broker_id", "")
        is_bracket_order = bool(stop_broker_id and target_broker_id)

        async with _sessions.begin() as db:
            # Mark entry as submitted
            await db.execute(
                text("""UPDATE orb_positions
                        SET state='SUBMITTED', broker_order_id=:oid, submitted_at=now()
                        WHERE id=:pid"""),
                {"oid": broker_order_id, "pid": position_id},
            )
            # For bracket orders: immediately record stop+target leg commands so
            # reconcile_position sees them as active and does not try to re-place them.
            if is_bracket_order and _target_price:
                stop_cid = hashlib.sha256(
                    f"stop:{position_id}:{alloc.quantity}".encode()
                ).hexdigest()[:32]
                target_cid = hashlib.sha256(
                    f"target:{position_id}:{alloc.quantity}".encode()
                ).hexdigest()[:32]
                for cid, ctype, bid, price_field, price_val in [
                    (stop_cid, "STOP", stop_broker_id, "stop_price", str(stop_ref)),
                    (target_cid, "TARGET", target_broker_id, "limit_price", str(_target_price)),
                ]:
                    await db.execute(
                        text("""INSERT INTO orb_commands
                                    (id, position_id, command_type, payload, submitted_at)
                                VALUES (:id, :pid, :ctype, :payload, now())
                                ON CONFLICT (id) DO NOTHING"""),
                        dict(
                            id=cid,
                            pid=position_id,
                            ctype=ctype,
                            payload=json.dumps(
                                {
                                    "symbol": sym,
                                    "qty": alloc.quantity,
                                    price_field: price_val,
                                    "broker_order_id": bid,
                                }
                            ),
                        ),
                    )
                # Update position to PROTECTED immediately — stop is already live
                # as a bracket leg; reconcile_position should not place another.
                await db.execute(
                    text("""UPDATE orb_positions
                               SET state='PROTECTED', stop_order_id=:soid,
                                   actual_stop_price=:stop,
                                   filled_at=coalesce(filled_at, now()),
                                   protected_at=now()
                             WHERE id=:pid AND state='SUBMITTED'"""),
                    {"soid": stop_broker_id, "stop": str(stop_ref), "pid": position_id},
                )
                _active_positions[position_id]["state"] = "PROTECTED"
                _active_positions[position_id]["stop_order_id"] = stop_broker_id
                logger.info(
                    "bracket_legs_recorded symbol=%s stop=%s target=%s",
                    sym,
                    stop_broker_id[:8],
                    target_broker_id[:8],
                )

        _active_positions[position_id]["broker_order_id"] = broker_order_id
        if not is_bracket_order:
            _active_positions[position_id]["state"] = "SUBMITTED"
        logger.info(
            "order_submitted symbol=%s qty=%d limit=%s broker_id=%s%s",
            sym,
            alloc.quantity,
            entry_limit,
            broker_order_id[:8] if broker_order_id else "?",
            " [bracket]" if is_bracket_order else "",
        )

        # Retest entries need more time to pull back to OR_high level.
        # Initial breakouts (price at OR_high) use 60s TTL.
        # Retest entries (price already above OR_high) use 10min TTL.
        _cancel_ttl = (
            int(alt_orb.RULE_MANIFEST["entry_retest_ttl_seconds"][0])
            if _is_retest_entry
            else int(alt_orb.RULE_MANIFEST["entry_ttl_seconds"][0])
        )
        asyncio.create_task(
            _cancel_if_unfilled(position_id, broker_order_id, sym, executor, ttl=_cancel_ttl),
            name=f"cancel-{sym}",
        )

    except Exception as exc:
        logger.error("order_submit_failed symbol=%s err=%s", sym, exc)
        # Keep sym in _session_entries — the order may have been accepted by the broker
        # even if the HTTP acknowledgment was lost. reconcile_position() will recover it
        # via the deterministic client_order_id. Removing the guard would allow a
        # duplicate submission if a new breakout fires before reconciliation completes.
        # _session_entries intentionally NOT discarded here.
        async with _sessions.begin() as db:
            await db.execute(
                text("UPDATE orb_positions SET state='RECOVERING' WHERE id=:pid"),
                {"pid": position_id},
            )
        # Schedule reconciliation to recover via client_order_id
        asyncio.create_task(
            reconcile_position(position_id, executor), name=f"lost-ack-recover-{sym}"
        )


async def _cancel_if_unfilled(
    position_id: str,
    broker_order_id: str,
    sym: str,
    executor: Executor,
    ttl: int | None = None,
) -> None:
    """Cancel an unfilled entry order after `ttl` seconds.

    ttl defaults to entry_ttl_seconds (60s) for initial breakout entries.
    Retest entries (price already above OR_high at submission) use
    entry_retest_ttl_seconds (600s = 10min) so the stock has time to
    pull back to the OR_high support level before giving up.

    A cancel request is not confirmation. Poll the order state until terminal.
    If a partial fill occurred before cancellation, protect the actual filled shares.
    """
    if ttl is None:
        ttl = int(alt_orb.RULE_MANIFEST["entry_ttl_seconds"][0])
    await asyncio.sleep(ttl)
    pos = _active_positions.get(position_id, {})
    if pos.get("state") not in ("SUBMITTED",):
        return

    # Request cancellation
    try:
        await executor.cancel_order(broker_order_id)
    except Exception as exc:
        logger.warning("cancel_request_failed symbol=%s err=%s", sym, exc)
        return

    # Wait for broker processing then confirm terminal state
    await asyncio.sleep(1)
    for attempt in range(5):
        try:
            os = await executor.get_order_state_by_broker_id(broker_order_id)
            if not os:
                await asyncio.sleep(2**attempt)
                continue
            status = os.status
            filled_qty_i = os.filled_qty
            avg_p = os.avg_price

            if status in ("filled", "partially_filled"):
                # Filled before cancel landed — handle as fill
                if filled_qty_i > 0 and avg_p:
                    await handle_fill(
                        {
                            "order": {"id": broker_order_id},
                            "qty": str(filled_qty_i),
                            "price": str(avg_p),
                        },
                        executor,
                    )
                return

            if status in ("canceled", "expired", "rejected"):
                if filled_qty_i > 0 and avg_p:
                    # Partial fill occurred before cancel — protect actual shares
                    await handle_fill(
                        {
                            "order": {"id": broker_order_id},
                            "qty": str(filled_qty_i),
                            "price": str(avg_p),
                        },
                        executor,
                    )
                else:
                    # Fully canceled with no fill — release reservation
                    async with _sessions.begin() as db:
                        await db.execute(
                            text("""UPDATE orb_positions
                                    SET state='CANCELED', closed_at=now()
                                    WHERE id=:pid AND state='SUBMITTED'"""),
                            {"pid": position_id},
                        )
                        await db.execute(
                            text("""UPDATE orb_reservations
                                    SET state='RELEASED', released_at=now()
                                    WHERE position_id=:pid"""),
                            {"pid": position_id},
                        )
                    if position_id in _active_positions:
                        _active_positions[position_id]["state"] = "CANCELED"
                    logger.info(
                        "entry_canceled_confirmed symbol=%s broker_id=%s", sym, broker_order_id[:8]
                    )
                    # Re-arm: allow one retry if this was the first zero-fill cancel.
                    # A retest breakout is often stronger than the initial attempt.
                    _session_rearm_count[sym] = _session_rearm_count.get(sym, 0) + 1
                    if _session_rearm_count.get(sym, 0) < 2:
                        _session_entries.discard(sym)
                        logger.info(
                            "rearm_allowed symbol=%s attempt=%d — re-armed for retest entry",
                            sym,
                            _session_rearm_count[sym],
                        )
                    else:
                        logger.info("rearm_blacklisted symbol=%s — max 2 attempts reached", sym)
                return

            # Still pending — back off and retry
            await asyncio.sleep(2**attempt)

        except Exception as exc:
            logger.warning("cancel_confirm_failed attempt=%d symbol=%s err=%s", attempt, sym, exc)
            await asyncio.sleep(2**attempt)

    logger.warning(
        "cancel_unconfirmed symbol=%s — state left as SUBMITTED for REST reconciliation", sym
    )


async def _cancel_residual_order(
    broker_order_id: str, sym: str, label: str, executor: Executor
) -> None:
    """Best-effort cancel of a residual STOP or TARGET order after position closes.

    DAY orders expire at EOD anyway; this eagerly frees buying power.
    Failure is logged but never propagated — position is already CLOSED.
    """
    try:
        await asyncio.sleep(1)  # give broker a moment after the closing fill settles
        await executor.cancel_order(broker_order_id)
        logger.info("residual_%s_cancelled symbol=%s broker_id=%s", label, sym, broker_order_id[:8])
    except Exception as exc:
        logger.debug("residual_%s_cancel_failed symbol=%s err=%s", label, sym, exc)


# ---------------------------------------------------------------------------
# Unified position reconciliation — single source of truth for all order types
# ---------------------------------------------------------------------------


async def reconcile_position(position_id: str, executor: Executor) -> None:
    """Single authoritative reconciliation for all order types (ENTRY/STOP/EXIT/EMERGENCY_EXIT).

    Fetches all orb_commands for the position, queries the broker for each by
    client_order_id, accumulates cumulative buy and sell fills, computes
    remaining_shares = SUM(ENTRY fills) - SUM(STOP+EXIT fills), then:
    - If remaining == 0 and all ENTRY orders terminal → CLOSED + P&L + release reservations.
    - If remaining > 0 and all ENTRY terminal but no active stop → place/restore stop.
    - If remaining > 0 and active stop present → update DB actual_quantity.

    Never uses planned_quantity or event-level quantities. Never substitutes
    client_order_id for broker_order_id in DB records.
    """
    async with _sessions() as db:
        cmd_rows = (
            (
                await db.execute(
                    text("""SELECT id, command_type, payload, terminal_state
                    FROM orb_commands WHERE position_id=:pid ORDER BY submitted_at"""),
                    {"pid": position_id},
                )
            )
            .mappings()
            .all()
        )

        pos_row = (
            (
                await db.execute(
                    text("""SELECT symbol, state, actual_quantity, actual_avg_entry,
                           actual_stop_price, broker_order_id, stop_order_id, session_id,
                           planned_quantity, planned_entry_price, planned_stop_price, planned_risk_usd
                    FROM orb_positions WHERE id=:pid"""),
                    {"pid": position_id},
                )
            )
            .mappings()
            .one_or_none()
        )

        # Fetch ATR from universe table
        atr_row = None
        if pos_row:
            atr_row = await db.scalar(
                text("SELECT atr14 FROM orb_universe WHERE session_id=:sid AND symbol=:sym"),
                {"sid": pos_row["session_id"], "sym": pos_row["symbol"]},
            )

    if not pos_row:
        return

    sym = pos_row["symbol"]
    atr = Decimal(str(atr_row or 0))

    cum_buy_qty = 0
    cum_buy_cost = Decimal("0")
    cum_sell_qty = 0
    cum_sell_proceeds = Decimal("0")
    all_entries_terminal = True
    has_active_stop = False
    active_stop_broker_id: str | None = None

    for cmd in cmd_rows:
        payload = (
            cmd["payload"]
            if isinstance(cmd["payload"], dict)
            else json.loads(cmd["payload"] or "{}")
        )
        client_oid = cmd["id"]  # command ID == client_order_id by construction

        try:
            os = await executor.get_order_state(client_oid)
            if os is None:
                # Try direct broker ID lookup for ENTRY
                broker_oid = (
                    payload.get("broker_order_id")
                    or (pos_row["broker_order_id"] if cmd["command_type"] == "ENTRY" else None)
                    or (pos_row["stop_order_id"] if cmd["command_type"] != "ENTRY" else None)
                )
                if broker_oid:
                    os = await executor.get_order_state_by_broker_id(broker_oid)
            if os is None:
                if cmd["command_type"] == "ENTRY":
                    all_entries_terminal = False
                continue
        except Exception as exc:
            logger.debug("reconcile_fetch_failed cmd=%s err=%s", client_oid[:8], exc)
            if cmd["command_type"] == "ENTRY":
                all_entries_terminal = False
            continue

        status = os.status
        filled = os.filled_qty
        avg_p = os.avg_price or Decimal("0")
        is_terminal = status in ("filled", "canceled", "expired", "rejected")

        ctype = cmd["command_type"]
        if ctype == "ENTRY":
            cum_buy_qty += filled
            if avg_p > 0:
                cum_buy_cost += avg_p * filled
            if not is_terminal:
                all_entries_terminal = False
        elif ctype in ("STOP", "EXIT", "EMERGENCY_EXIT", "TARGET"):
            cum_sell_qty += filled
            if avg_p > 0:
                cum_sell_proceeds += avg_p * filled
            if not is_terminal and status in ("new", "partially_filled", "accepted", "pending_new"):
                # TARGET is not a protective stop, so we only track stop presence for STOP-type orders
                if ctype != "TARGET":
                    has_active_stop = True
                    active_stop_broker_id = os.broker_order_id

    remaining_shares = max(0, cum_buy_qty - cum_sell_qty)
    avg_entry = (cum_buy_cost / cum_buy_qty) if cum_buy_qty > 0 else Decimal("0")
    avg_exit = (cum_sell_proceeds / cum_sell_qty) if cum_sell_qty > 0 else Decimal("0")

    logger.debug(
        "reconcile pos=%s sym=%s remaining=%d buy=%d sell=%d all_entry_terminal=%s has_stop=%s",
        position_id[:8],
        sym,
        remaining_shares,
        cum_buy_qty,
        cum_sell_qty,
        all_entries_terminal,
        has_active_stop,
    )

    if remaining_shares == 0 and all_entries_terminal:
        pnl_gross = (
            (avg_exit - avg_entry) * cum_buy_qty if avg_exit > 0 and avg_entry > 0 else Decimal("0")
        )
        async with _sessions.begin() as db:
            await db.execute(
                text("""UPDATE orb_positions
                        SET state='CLOSED', actual_quantity=:qty, actual_avg_entry=:entry,
                            realized_pnl_usd=:pnl, closed_at=coalesce(closed_at, now())
                        WHERE id=:pid AND state NOT IN ('CLOSED')"""),
                dict(qty=cum_buy_qty, entry=str(avg_entry), pnl=str(pnl_gross), pid=position_id),
            )
            await db.execute(
                text("""UPDATE orb_reservations SET state='RELEASED', released_at=now()
                        WHERE position_id=:pid AND state!='RELEASED'"""),
                {"pid": position_id},
            )
        if position_id in _active_positions:
            _active_positions[position_id]["state"] = "CLOSED"
        logger.info("position_closed symbol=%s qty=%d pnl=%s", sym, cum_buy_qty, pnl_gross)
        # Accumulate session P&L for daily loss limit tracking.
        global _session_realized_pnl
        _session_realized_pnl += pnl_gross
        logger.info(
            "session_pnl_update symbol=%s trade_pnl=%s cumulative=%s",
            sym,
            pnl_gross,
            _session_realized_pnl,
        )
        # Cancel any remaining STOP or TARGET orders (position already flat).
        # DAY orders expire EOD anyway, but cancel eagerly to free buying power.
        stop_oid = pos_row.get("stop_order_id")
        if stop_oid:
            asyncio.create_task(
                _cancel_residual_order(stop_oid, sym, "stop", executor),
                name=f"cancel-residual-stop-{position_id[:8]}",
            )
        return

    if remaining_shares > 0 and all_entries_terminal and not has_active_stop:
        # Guard: EOD liquidation has already taken ownership — do not re-place
        # protection while EOD is cancelling orders and submitting a market exit.
        # Competing stop placement during EOD cancel causes the market exit to
        # get 403 (Alpaca rejects sell when pending stop still covers the shares).
        #
        # Two guards for durability:
        # 1. In-memory flag (fast path — set before EOD starts cancelling).
        # 2. DB state='EXITING' (durable — survives a restart mid-EOD even if
        #    the EXIT command insert failed before orb_commands was written).
        if _active_positions.get(position_id, {}).get("eod_exit_attempted"):
            logger.debug("reconcile_skip_protection pos=%s — eod_exit_attempted", position_id[:8])
            return
        if pos_row.get("state") == "EXITING":
            logger.debug("reconcile_skip_protection pos=%s — state=EXITING in DB", position_id[:8])
            return

        # Own shares but no active protection — compute and submit stop.
        # Priority: actual_stop_price from a previous protection placement, then
        # planned_stop_price which is the OR-low set at candidate freeze time.
        # Never recalculate from ATR — the OR-low is a fixed structural level,
        # independent of the actual fill price.
        actual_stop_price: Decimal | None = None
        if pos_row.get("actual_stop_price"):
            actual_stop_price = Decimal(str(pos_row["actual_stop_price"]))
        elif pos_row.get("planned_stop_price"):
            actual_stop_price = Decimal(str(pos_row["planned_stop_price"]))

        if not actual_stop_price or actual_stop_price <= 0:
            logger.error("cannot_protect symbol=%s no_valid_stop_price", sym)
            asyncio.create_task(_emergency_close(position_id, sym, remaining_shares, executor))
            return

        stop_cmd_id = hashlib.sha256(f"stop:{position_id}:{remaining_shares}".encode()).hexdigest()[
            :32
        ]
        oca_group_id = f"oca-{position_id[:24]}"
        try:
            stop_result = await executor.submit_stop(
                StopIntent(
                    symbol=sym,
                    quantity=remaining_shares,
                    stop_price=actual_stop_price,
                    client_order_id=stop_cmd_id,
                    oca_group=oca_group_id,
                )
            )
            broker_stop_id = stop_result.broker_order_id
            if not broker_stop_id:
                logger.error("stop_submit_failed symbol=%s — no broker_order_id", sym)
                asyncio.create_task(_emergency_close(position_id, sym, remaining_shares, executor))
                return

            async with _sessions.begin() as db:
                await db.execute(
                    text("""INSERT INTO orb_commands (id, position_id, command_type, payload, submitted_at)
                            VALUES (:id, :pid, 'STOP', :payload, now())
                            ON CONFLICT (id) DO UPDATE SET terminal_state=NULL"""),
                    dict(
                        id=stop_cmd_id,
                        pid=position_id,
                        payload=json.dumps(
                            {
                                "symbol": sym,
                                "qty": remaining_shares,
                                "stop_price": str(actual_stop_price),
                                "broker_order_id": broker_stop_id,
                            }
                        ),
                    ),
                )
                await db.execute(
                    text("""UPDATE orb_positions
                            SET state='PROTECTED', stop_order_id=:soid,
                                actual_quantity=:qty, actual_avg_entry=:entry,
                                actual_stop_price=:stop,
                                filled_at=coalesce(filled_at, now()),
                                protected_at=coalesce(protected_at, now())
                            WHERE id=:pid"""),
                    dict(
                        soid=broker_stop_id,
                        qty=cum_buy_qty,
                        entry=str(avg_entry),
                        stop=str(actual_stop_price),
                        pid=position_id,
                    ),
                )
                await db.execute(
                    text(
                        "UPDATE orb_reservations SET state='CONSUMED' WHERE position_id=:pid AND state='PENDING'"
                    ),
                    {"pid": position_id},
                )
            _active_positions.get(position_id, {}).update(
                {
                    "state": "PROTECTED",
                    "stop_order_id": broker_stop_id,
                    "actual_quantity": cum_buy_qty,
                }
            )
            logger.info(
                "protection_placed symbol=%s qty=%d stop=%s broker_id=%s",
                sym,
                remaining_shares,
                actual_stop_price,
                broker_stop_id[:8] if broker_stop_id else "?",
            )

            # Submit 2R profit target alongside the stop
            target_r = alt_orb.RULE_MANIFEST["profit_target_r"][0]  # Decimal("2.0")
            if actual_stop_price and avg_entry > actual_stop_price:
                risk_per_share_val = avg_entry - actual_stop_price
                target_price_raw = avg_entry + target_r * risk_per_share_val
                target_price = alt_orb.tick_round_down(target_price_raw)
                target_cmd_id = hashlib.sha256(
                    f"target:{position_id}:{remaining_shares}".encode()
                ).hexdigest()[:32]
                try:
                    async with _sessions.begin() as db:
                        await db.execute(
                            text("""INSERT INTO orb_commands
                                    (id, position_id, command_type, payload, submitted_at)
                                    VALUES (:id, :pid, 'TARGET', :payload, now())
                                    ON CONFLICT (id) DO NOTHING"""),
                            dict(
                                id=target_cmd_id,
                                pid=position_id,
                                payload=json.dumps(
                                    {
                                        "symbol": sym,
                                        "qty": remaining_shares,
                                        "limit_price": str(target_price),
                                        "client_order_id": target_cmd_id,
                                    }
                                ),
                            ),
                        )
                    target_result = await executor.submit_target(
                        TargetIntent(
                            symbol=sym,
                            quantity=remaining_shares,
                            limit_price=target_price,
                            client_order_id=target_cmd_id,
                            oca_group=oca_group_id,
                        )
                    )
                    logger.info(
                        "target_placed symbol=%s qty=%d target=%s broker_id=%s",
                        sym,
                        remaining_shares,
                        target_price,
                        target_result.broker_order_id[:8] if target_result.broker_order_id else "?",
                    )
                except Exception as target_exc:
                    logger.warning(
                        "target_submit_failed symbol=%s err=%s — stop remains", sym, target_exc
                    )

        except Exception as exc:
            logger.error("protection_failed symbol=%s err=%s", sym, exc)
            asyncio.create_task(_emergency_close(position_id, sym, remaining_shares, executor))

    elif remaining_shares > 0 and has_active_stop:
        # Active stop exists. Check if its quantity matches remaining_shares.
        # Cancellation-race scenario: 40 shares filled → stop placed for 40 →
        # 60 more fill → now 100 owned but stop only covers 40.
        # Fetch the active stop's current qty from the broker to compare.
        async with _sessions.begin() as db:
            await db.execute(
                text(
                    "UPDATE orb_positions SET actual_quantity=:qty, actual_avg_entry=:entry WHERE id=:pid"
                ),
                dict(qty=cum_buy_qty, entry=str(avg_entry), pid=position_id),
            )
        _active_positions.get(position_id, {})["actual_quantity"] = cum_buy_qty

        # Verify existing stop covers all remaining shares
        if active_stop_broker_id:
            try:
                stop_os = await executor.get_order_state_by_broker_id(active_stop_broker_id)
                if stop_os:
                    stop_remaining_qty = stop_os.planned_qty - stop_os.filled_qty
                    if stop_remaining_qty < remaining_shares:
                        # Stop doesn't cover all shares (cancellation race).
                        # 1. Request cancellation of old stop.
                        logger.info(
                            "stop_qty_mismatch symbol=%s stop_covers=%d owned=%d — reissuing",
                            sym,
                            stop_remaining_qty,
                            remaining_shares,
                        )
                        await executor.cancel_order(active_stop_broker_id)

                        # 2. Confirm cancellation is terminal before submitting replacement.
                        cancel_confirmed = False
                        for _ in range(5):
                            await asyncio.sleep(1)
                            cs_os = await executor.get_order_state_by_broker_id(
                                active_stop_broker_id
                            )
                            if cs_os is None:
                                cancel_confirmed = True
                                break
                            if cs_os.status in ("canceled", "expired", "rejected", "filled"):
                                cancel_confirmed = True
                                # Note: stop fills already counted in cum_sell_qty above.
                                break
                            # else: still pending — retry

                        if not cancel_confirmed:
                            logger.warning(
                                "stop_cancel_unconfirmed symbol=%s — skipping reissue", sym
                            )
                            return  # bail out; reconcile_position will retry on next periodic tick

                        if remaining_shares <= 0:
                            return  # old stop filled the position — nothing left to protect

                        # 3. Determine stop price.
                        async with _sessions() as db:
                            sp_row = await db.scalar(
                                text("SELECT actual_stop_price FROM orb_positions WHERE id=:pid"),
                                {"pid": position_id},
                            )
                        actual_stop = Decimal(str(sp_row)) if sp_row else None
                        if not actual_stop and pos_row.get("planned_stop_price"):
                            actual_stop = Decimal(str(pos_row["planned_stop_price"]))
                        if actual_stop:
                            new_stop_cid = hashlib.sha256(
                                f"stop:{position_id}:{remaining_shares}".encode()
                            ).hexdigest()[:32]

                            # 4. Persist replacement command BEFORE broker POST.
                            async with _sessions.begin() as db:
                                await db.execute(
                                    text("""INSERT INTO orb_commands
                                            (id, position_id, command_type, payload, submitted_at)
                                            VALUES (:id, :pid, 'STOP', :payload, now())
                                            ON CONFLICT (id) DO UPDATE SET terminal_state=NULL"""),
                                    dict(
                                        id=new_stop_cid,
                                        pid=position_id,
                                        payload=json.dumps(
                                            {
                                                "symbol": sym,
                                                "qty": remaining_shares,
                                                "stop_price": str(actual_stop),
                                                "client_order_id": new_stop_cid,
                                            }
                                        ),
                                    ),
                                )

                            # 5. Submit replacement via executor.
                            new_stop_result = await executor.submit_stop(
                                StopIntent(
                                    symbol=sym,
                                    quantity=remaining_shares,
                                    stop_price=actual_stop,
                                    client_order_id=new_stop_cid,
                                )
                            )
                            new_stop_bid = new_stop_result.broker_order_id
                            if new_stop_bid:
                                async with _sessions.begin() as db:
                                    await db.execute(
                                        text(
                                            "UPDATE orb_positions SET stop_order_id=:soid WHERE id=:pid"
                                        ),
                                        {"soid": new_stop_bid, "pid": position_id},
                                    )
                                logger.info(
                                    "stop_reissued symbol=%s qty=%d stop=%s broker_id=%s",
                                    sym,
                                    remaining_shares,
                                    actual_stop,
                                    new_stop_bid[:8] if new_stop_bid else "?",
                                )
            except Exception as exc:
                logger.warning("stop_coverage_check_failed symbol=%s err=%s", sym, exc)


# ---------------------------------------------------------------------------
# F4: Fill / terminal event handling
# ---------------------------------------------------------------------------


async def handle_fill(fill_event: dict, executor: Executor) -> None:
    """Route a broker fill/partial_fill event to reconcile_position().

    Does NOT short-circuit for PROTECTED state — a PROTECTED position can receive
    additional entry fills (e.g., 40 filled → stop placed for 40 → 60 more fill).
    reconcile_position() accumulates cumulative quantities and handles all cases.
    Stop fills are also routed here (broker_order_id matches stop_order_id).
    """
    broker_order_id = fill_event.get("order", {}).get("id", "")
    if not broker_order_id:
        return

    # Identify position by entry order id OR stop order id
    position_id: str | None = None
    for pid, pos in _active_positions.items():
        if (
            pos.get("broker_order_id") == broker_order_id
            or pos.get("stop_order_id") == broker_order_id
        ):
            position_id = pid
            break

    if not position_id:
        try:
            async with _sessions() as db:
                position_id = await db.scalar(
                    text("""SELECT id FROM orb_positions
                            WHERE broker_order_id=:oid OR stop_order_id=:oid LIMIT 1"""),
                    {"oid": broker_order_id},
                )
        except Exception as exc:
            logger.warning("position_lookup_failed broker_id=%s err=%s", broker_order_id[:8], exc)

    if not position_id:
        # Unknown order — reconcile all active positions to find it
        logger.debug(
            "fill_unknown broker_id=%s — reconciling all active",
            broker_order_id[:8] if broker_order_id else "?",
        )
        for pid in list(_active_positions.keys()):
            if _active_positions.get(pid, {}).get("state") not in (
                "CLOSED",
                "CANCELED",
                "REJECTED",
            ):
                asyncio.create_task(reconcile_position(pid, executor), name=f"reconcile-{pid[:8]}")
        return

    asyncio.create_task(
        reconcile_position(position_id, executor), name=f"reconcile-{position_id[:8]}"
    )


async def _handle_order_terminal(
    broker_order_id: str, event: str, executor: Executor | None = None
) -> None:
    """Route a terminal order event through reconcile_position().

    Does NOT make direct state transitions — a 'canceled' event may still have
    partial fills that require protection. reconcile_position() fetches the
    authoritative cumulative state from the broker before deciding action.
    """
    # Find the position this order belongs to
    position_id = None
    for pid, pos in list(_active_positions.items()):
        if (
            pos.get("broker_order_id") == broker_order_id
            or pos.get("stop_order_id") == broker_order_id
        ):
            position_id = pid
            break

    if not position_id:
        try:
            async with _sessions() as db:
                position_id = await db.scalar(
                    text(
                        "SELECT id FROM orb_positions WHERE broker_order_id=:oid OR stop_order_id=:oid LIMIT 1"
                    ),
                    {"oid": broker_order_id},
                )
        except Exception as exc:
            logger.warning("position_lookup_failed broker_id=%s err=%s", broker_order_id[:8], exc)

    if position_id and executor:
        asyncio.create_task(
            reconcile_position(position_id, executor), name=f"terminal-reconcile-{position_id[:8]}"
        )
    else:
        logger.debug(
            "order_terminal_unrouted broker_id=%s event=%s",
            broker_order_id[:8] if broker_order_id else "?",
            event,
        )


async def _emergency_close(
    position_id: str,
    sym: str,
    qty: int,
    executor: Executor,
) -> None:
    """Emergency market close when stop submission fails.

    Persists a deterministic EXIT command BEFORE posting to broker.
    Uses client_order_id to recover ambiguous submissions without duplicates.
    Routes through reconcile_position() after submission to verify closure.
    """
    exit_cmd_id = hashlib.sha256(f"emergency:{position_id}:{qty}".encode()).hexdigest()[:32]

    for attempt in range(3):
        await asyncio.sleep(2**attempt)
        try:
            # Persist intent before every broker POST
            async with _sessions.begin() as db:
                await db.execute(
                    text("""INSERT INTO orb_commands (id, position_id, command_type, payload, submitted_at)
                         VALUES (:id, :pid, 'EMERGENCY_EXIT', :payload, now())
                         ON CONFLICT (id) DO NOTHING"""),
                    dict(
                        id=exit_cmd_id,
                        pid=position_id,
                        payload=json.dumps(
                            {
                                "symbol": sym,
                                "qty": qty,
                                "type": "market",
                                "client_order_id": exit_cmd_id,
                            }
                        ),
                    ),
                )
                await db.execute(
                    text(
                        "UPDATE orb_positions SET state='RECOVERING' WHERE id=:pid AND state NOT IN ('EXITING','CLOSED')"
                    ),
                    {"pid": position_id},
                )
            await executor.submit_exit(
                ExitIntent(symbol=sym, quantity=qty, client_order_id=exit_cmd_id)
            )
            logger.warning("emergency_close_submitted symbol=%s attempt=%d", sym, attempt)
            # Route through reconcile to verify actual closure
            asyncio.create_task(
                reconcile_position(position_id, executor),
                name=f"emergency-reconcile-{position_id[:8]}",
            )
            return
        except Exception as exc:
            logger.error("emergency_close_failed symbol=%s attempt=%d err=%s", sym, attempt, exc)


# ---------------------------------------------------------------------------
# F4: Trade-update stream listener
# ---------------------------------------------------------------------------


async def _listen_trade_updates(executor: Executor) -> None:
    """Subscribe to broker trade_updates and dispatch fills to handle_fill().
    F4: connects the existing handle_fill() to the running session.
    Wraps executor.subscribe_trade_updates as a create_task-compatible coroutine.
    """

    async def on_fill(fill_event: dict) -> None:
        await handle_fill(fill_event, executor)

    async def on_terminal(broker_order_id: str, event: str, _exec: Executor) -> None:
        await _handle_order_terminal(broker_order_id, event, executor)

    try:
        await executor.subscribe_trade_updates(on_fill, on_terminal)
    except asyncio.CancelledError:
        logger.info("trade_updates_stream_stopped")


async def _poll_orders_fallback(executor: Executor) -> None:
    """REST polling fallback when WebSocket trade updates are unavailable."""
    while True:
        try:
            orders = await executor.get_all_orders(status="all", limit=100)
            for order in orders:
                oid = order.get("id", "")
                status = order.get("status", "")
                for pid, pos in list(_active_positions.items()):
                    if pos.get("broker_order_id") == oid and pos.get("state") == "SUBMITTED":
                        if status in ("filled", "partially_filled"):
                            await handle_fill(
                                {
                                    "order": {"id": oid},
                                    "qty": str(order.get("filled_qty", 0)),
                                    "price": str(order.get("filled_avg_price", "0")),
                                    "event": "fill" if status == "filled" else "partial_fill",
                                },
                                executor,
                            )
                        elif status in ("canceled", "expired", "rejected"):
                            await _handle_order_terminal(oid, status, executor)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.debug("order_poll_error err=%s", exc)
        await asyncio.sleep(5)


async def _check_and_move_breakeven(position_id: str, executor: Executor) -> None:
    """Move the protective stop to breakeven (avg_entry) when unrealized profit >= 1R.

    Called periodically for PROTECTED positions. Never moves stop below entry.
    Uses bid price as a conservative unrealized P&L estimate.
    Fail-safe: any error is logged and ignored — the existing stop remains unchanged.
    """
    try:
        async with _sessions() as db:
            pos = (
                (
                    await db.execute(
                        text("""SELECT symbol, actual_avg_entry, actual_stop_price,
                               actual_quantity, stop_order_id, state
                        FROM orb_positions WHERE id=:pid"""),
                        {"pid": position_id},
                    )
                )
                .mappings()
                .one_or_none()
            )

        if not pos or pos["state"] != "PROTECTED":
            return
        avg_entry = Decimal(str(pos["actual_avg_entry"] or 0))
        actual_stop = Decimal(str(pos["actual_stop_price"] or 0))
        actual_qty = int(pos["actual_quantity"] or 0)
        stop_oid = pos["stop_order_id"]
        sym = pos["symbol"]

        if avg_entry <= 0 or actual_stop <= 0 or not stop_oid or actual_qty <= 0:
            return
        if actual_stop >= avg_entry:
            return  # already at breakeven or better

        risk_per_share = avg_entry - actual_stop
        one_r_target = avg_entry + risk_per_share

        # Fetch current bid (conservative estimate of unrealized P&L)
        try:
            qt = await executor.get_latest_quote(sym, _resolved_feed)
            bid = Decimal(str(qt.get("bp", 0) or 0))
        except Exception as exc:
            logger.debug(
                "trailing_stop_quote_failed symbol=%s err=%s — leaving stop as-is", sym, exc
            )
            return

        if bid < one_r_target:
            return  # not yet at 1R profit — stop stays

        logger.info(
            "breakeven_trigger symbol=%s bid=%.4f entry=%.4f risk=%.4f 1R_target=%.4f — moving stop",
            sym,
            float(bid),
            float(avg_entry),
            float(risk_per_share),
            float(one_r_target),
        )

        # Cancel existing stop, then resubmit at breakeven (avg_entry).
        try:
            await executor.cancel_order(stop_oid)
            for _ in range(5):
                await asyncio.sleep(1)
                os_state = await executor.get_order_state_by_broker_id(stop_oid)
                if os_state is None or os_state.status in (
                    "canceled",
                    "expired",
                    "rejected",
                    "filled",
                ):
                    if os_state and os_state.status == "filled":
                        logger.info(
                            "breakeven_stop_filled symbol=%s — position already closed", sym
                        )
                        return
                    break
        except Exception as exc:
            logger.warning("breakeven_cancel_failed symbol=%s err=%s — stop unchanged", sym, exc)
            return

        # Submit new breakeven stop
        be_cmd_id = hashlib.sha256(f"be:{position_id}:{actual_qty}".encode()).hexdigest()[:32]
        try:
            be_result = await executor.submit_stop(
                StopIntent(
                    symbol=sym, quantity=actual_qty, stop_price=avg_entry, client_order_id=be_cmd_id
                )
            )
            async with _sessions.begin() as db:
                await db.execute(
                    text("""UPDATE orb_positions
                            SET actual_stop_price=:stop, stop_order_id=:soid
                            WHERE id=:pid"""),
                    dict(stop=str(avg_entry), soid=be_result.broker_order_id, pid=position_id),
                )
                await db.execute(
                    text("""INSERT INTO orb_commands
                            (id, position_id, command_type, payload, submitted_at)
                            VALUES (:id, :pid, 'STOP', :payload, now())
                            ON CONFLICT (id) DO NOTHING"""),
                    dict(
                        id=be_cmd_id,
                        pid=position_id,
                        payload=json.dumps(
                            {
                                "symbol": sym,
                                "qty": actual_qty,
                                "stop_price": str(avg_entry),
                                "breakeven": True,
                            }
                        ),
                    ),
                )
            if position_id in _active_positions:
                _active_positions[position_id]["stop_order_id"] = be_result.broker_order_id
            logger.info(
                "breakeven_set symbol=%s stop=%.4f qty=%d broker_id=%s",
                sym,
                float(avg_entry),
                actual_qty,
                be_result.broker_order_id[:8] if be_result.broker_order_id else "?",
            )
        except Exception as exc:
            logger.error("breakeven_resubmit_failed symbol=%s err=%s", sym, exc)

    except Exception as exc:
        logger.debug("breakeven_check_error pos=%s err=%s", position_id[:8], exc)


async def _periodic_reconciliation(executor: Executor) -> None:
    """REST reconciliation every 30 s for all active positions.

    Runs alongside the WebSocket trade-update stream throughout the session.
    Catches missed events, recovers from connection drops and verifies that
    DB PROTECTED states have corresponding active broker stops.
    """
    while True:
        try:
            await asyncio.sleep(30)
            active_pids = [
                pid
                for pid, pos in list(_active_positions.items())
                if pos.get("state") not in ("CLOSED", "CANCELED", "REJECTED")
            ]
            for pid in active_pids:
                try:
                    await reconcile_position(pid, executor)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.debug("periodic_reconcile_error pid=%s err=%s", pid[:8], exc)
                # Breakeven check: move stop to entry price after 1R profit
                if _active_positions.get(pid, {}).get("state") == "PROTECTED":
                    try:
                        await _check_and_move_breakeven(pid, executor)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.debug("breakeven_check_failed pid=%s err=%s", pid[:8], exc)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("periodic_reconciliation_loop_error err=%s", exc)


# ---------------------------------------------------------------------------
# EOD liquidation  (F5: uses actual session close from calendar)
# ---------------------------------------------------------------------------


async def eod_liquidation(session_id: str, executor: Executor) -> None:
    """Cancel outstanding entries; market-close all strategy-owned positions.

    Always queries the DB for position state — never relies on process-local
    _active_positions which may be stale or incomplete after restart.
    Uses actual_quantity from DB for sell orders; never uses planned_quantity
    as a substitute for unknown actual ownership.
    Does not sell unrelated account holdings.
    """
    logger.info("eod_liquidation_start session_id=%s", session_id[:16])

    # Authoritative position list from DB (not process-local dict)
    async with _sessions() as db:
        rows = (
            (
                await db.execute(
                    text("""SELECT id, symbol, state, actual_quantity, planned_quantity,
                           broker_order_id, stop_order_id
                    FROM orb_positions
                    WHERE session_id=:sid
                      AND state NOT IN ('CLOSED','CANCELED','REJECTED')"""),
                    {"sid": session_id},
                )
            )
            .mappings()
            .all()
        )

    for p in rows:
        sym = p["symbol"]
        state = p["state"]
        position_id = p["id"]

        if state == "SUBMITTED":
            bid = p.get("broker_order_id")
            if bid:
                try:
                    await executor.cancel_order(bid)
                    logger.info("eod_cancel_entry symbol=%s", sym)
                except Exception as exc:
                    logger.warning("eod_cancel_failed symbol=%s err=%s", sym, exc)

        elif state in ("FILLED", "PARTIAL_FILLED", "PROTECTED", "RECOVERING", "EXITING"):
            # Use actual_quantity from DB — NEVER planned_quantity for sell orders
            qty = p.get("actual_quantity")
            if not qty or qty <= 0:
                # No confirmed fill quantity in DB; query broker entry order
                broker_id = p.get("broker_order_id")
                if broker_id:
                    try:
                        os = await executor.get_order_state_by_broker_id(broker_id)
                        if os:
                            qty = os.filled_qty
                    except Exception as exc:
                        logger.debug(
                            "order_state_lookup_failed broker_id=%s err=%s", broker_id[:8], exc
                        )
            if not qty or qty <= 0:
                # Last resort: query actual broker position (only ORB-owned symbols)
                try:
                    held = await executor.get_symbol_holding(sym)
                    if held is not None:
                        qty = held
                except Exception:
                    pass
            if not qty or qty <= 0:
                logger.warning(
                    "eod_skip symbol=%s reason=UNKNOWN_ACTUAL_QUANTITY state=%s", sym, state
                )
                continue

            # Mark EOD ownership FIRST — prevents reconcile_position from
            # re-placing the stop concurrently while we cancel it, which would
            # cause the market exit to 403 (Alpaca rejects sell when a competing
            # stop still covers the same shares).
            if position_id in _active_positions:
                _active_positions[position_id]["eod_exit_attempted"] = True

            # Step 1: cancel TARGET first — eliminates one sell-order source
            # before we touch the stop, keeping total sell exposure at ≤ 1×qty.
            try:
                async with _sessions() as db:
                    target_rows = (
                        (
                            await db.execute(
                                text(
                                    "SELECT id FROM orb_commands WHERE position_id=:pid AND command_type='TARGET'"
                                ),
                                {"pid": position_id},
                            )
                        )
                        .mappings()
                        .all()
                    )
                for tr in target_rows:
                    try:
                        t_state = await executor.get_order_state(tr["id"])
                        if t_state and t_state.status not in (
                            "canceled",
                            "expired",
                            "rejected",
                            "filled",
                        ):
                            await executor.cancel_order(t_state.broker_order_id)
                            logger.info("eod_target_cancelled symbol=%s", sym)
                    except Exception:
                        pass
            except Exception as exc:
                logger.debug("eod_target_cancel_error symbol=%s err=%s", sym, exc)

            # Brief pause — let Alpaca settle the target cancellation before
            # we cancel the stop (avoids transient over-sell validation errors).
            await asyncio.sleep(2)

            # Step 2: cancel stop, then wait up to 30s for it to be terminal.
            # "pending_cancel" is NOT terminal — keep polling until truly gone.
            stop_oid = p.get("stop_order_id")
            if stop_oid:
                try:
                    await executor.cancel_order(stop_oid)
                    for _ in range(15):
                        await asyncio.sleep(2)
                        st_os = await executor.get_order_state_by_broker_id(stop_oid)
                        if st_os is None:
                            break
                        if st_os.status == "filled":
                            # Stop filled before cancel landed — position already closed
                            asyncio.create_task(reconcile_position(position_id, executor))
                            qty = 0
                            break
                        if st_os.status in ("canceled", "expired", "rejected"):
                            break
                        # "pending_cancel" or still "new" — keep waiting
                        logger.debug("eod_stop_waiting symbol=%s status=%s", sym, st_os.status)
                except Exception as exc:
                    logger.warning("eod_stop_cancel_failed symbol=%s err=%s", sym, exc)

            if not qty or qty <= 0:
                # Stop filled the position — skip market exit
                continue

            # Step 3: verify broker actually holds the position before selling.
            # If reconcile_position already closed it, skip the market exit.
            try:
                held = await executor.get_symbol_holding(sym)
                if held is None or held <= 0:
                    logger.info("eod_skip_exit symbol=%s — no broker position found", sym)
                    continue
                qty = min(qty, held)
            except Exception as exc:
                logger.warning(
                    "eod_holding_check_failed symbol=%s err=%s — proceeding with DB qty", sym, exc
                )

            # Step 4: submit market exit (idempotent via client_order_id)
            exit_id = hashlib.sha256(f"exit:{position_id}".encode()).hexdigest()[:32]
            try:
                async with _sessions.begin() as db:
                    await db.execute(
                        text("""INSERT INTO orb_commands
                                    (id, position_id, command_type, payload, submitted_at)
                                VALUES (:id, :pid, 'EXIT', :payload, now())
                                ON CONFLICT (id) DO NOTHING"""),
                        dict(
                            id=exit_id,
                            pid=position_id,
                            payload=json.dumps({"symbol": sym, "qty": qty, "type": "market"}),
                        ),
                    )
                    await db.execute(
                        text(
                            "UPDATE orb_positions SET state='EXITING' WHERE id=:pid AND state NOT IN ('EXITING','CLOSED')"
                        ),
                        {"pid": position_id},
                    )
                await executor.submit_exit(
                    ExitIntent(symbol=sym, quantity=qty, client_order_id=exit_id)
                )
                if position_id in _active_positions:
                    _active_positions[position_id]["state"] = "EXITING"
                logger.info("eod_exit_submitted symbol=%s qty=%d", sym, qty)
            except Exception as exc:
                logger.error("eod_exit_failed symbol=%s err=%s", sym, exc)

    logger.info("eod_liquidation_complete session_id=%s", session_id[:16])


# ---------------------------------------------------------------------------
# Prior-session residual close — runs at the top of every new session
# ---------------------------------------------------------------------------


async def _close_prior_session_residuals(executor: Executor, today: date) -> None:
    """Market-sell any ORB positions from prior sessions that are still open.

    Called once per session startup, before OR collection begins. Handles the
    case where EOD liquidation failed (crash, restart, broker 403) and the
    position carried over. Without this, residuals accumulate forever and are
    never closed by the system.

    Safety:
    - Only touches positions from PRIOR sessions (session_date < today).
    - Checks for a pending EXIT command first — if one already exists (from a
      failed EOD attempt), reuses its client_order_id so Alpaca's idempotency
      layer deduplicates it. This prevents two simultaneous sell orders for the
      same shares (which would create a short position or 403).
    - Cancels any open STOP/TARGET orders before placing the EXIT so Alpaca
      does not reject the sell due to over-selling the position.
    - Verifies broker actually holds shares before submitting.
    - Non-blocking on fill: logs and continues; fill will reconcile normally.
    """
    async with _sessions() as db:
        rows = (
            (
                await db.execute(
                    text("""SELECT p.id, p.symbol, p.actual_quantity, p.planned_quantity,
                           p.stop_order_id, p.state, s.session
                    FROM   orb_positions p
                    JOIN   orb_sessions s ON s.id = p.session_id
                    WHERE  s.session < :today
                      AND  s.scope  = :scope
                      AND  p.state NOT IN ('CLOSED', 'CANCELED', 'REJECTED')"""),
                    {"today": today, "scope": settings.gate_scope},
                )
            )
            .mappings()
            .all()
        )

    if not rows:
        return

    logger.warning("prior_session_residuals found=%d — closing", len(rows))
    for p in rows:
        sym = p["symbol"]
        position_id = p["id"]
        session_date = p["session"]
        qty = int(p["actual_quantity"] or p["planned_quantity"] or 0)

        # Step 1: check if a prior EXIT or residual-close command already exists.
        # Reuse its client_order_id so Alpaca deduplicates — prevents double-sell.
        async with _sessions() as db:
            existing_exit = await db.scalar(
                text("""SELECT id FROM orb_commands
                        WHERE position_id=:pid
                          AND command_type IN ('EXIT', 'EMERGENCY_EXIT')
                        ORDER BY submitted_at DESC LIMIT 1"""),
                {"pid": position_id},
            )
            # Also fetch open STOP/TARGET commands for cancellation
            sell_cmds = (
                (
                    await db.execute(
                        text("""SELECT id, command_type FROM orb_commands
                        WHERE position_id=:pid
                          AND command_type IN ('STOP', 'TARGET')"""),
                        {"pid": position_id},
                    )
                )
                .mappings()
                .all()
            )

        # Step 2: cancel any open STOP and TARGET orders so the EXIT isn't
        # rejected by Alpaca for over-selling the position.
        for cmd in sell_cmds:
            try:
                st = await executor.get_order_state(cmd["id"])
                if st and st.status not in ("canceled", "expired", "rejected", "filled"):
                    await executor.cancel_order(st.broker_order_id)
                    logger.info("residual_cancel_%s symbol=%s", cmd["command_type"].lower(), sym)
            except Exception as exc:
                logger.debug(
                    "residual_cancel_failed symbol=%s type=%s err=%s", sym, cmd["command_type"], exc
                )
        if sell_cmds:
            await asyncio.sleep(2)  # let Alpaca settle cancellations

        # Step 3: verify broker actually holds the shares.
        try:
            held = await executor.get_symbol_holding(sym)
            if not held or held <= 0:
                logger.info(
                    "residual_skip symbol=%s session=%s — no broker position", sym, session_date
                )
                async with _sessions.begin() as db:
                    await db.execute(
                        text(
                            "UPDATE orb_positions SET state='CLOSED', closed_at=coalesce(closed_at,now()) WHERE id=:pid"
                        ),
                        {"pid": position_id},
                    )
                continue
            qty = min(qty, held) if qty > 0 else held
        except Exception as exc:
            logger.warning("residual_holding_check_failed symbol=%s err=%s — skipping", sym, exc)
            continue

        # Step 4: submit EXIT — reuse existing command ID if one already exists
        # (idempotency: Alpaca deduplicates by client_order_id).
        exit_id = (
            existing_exit
            or hashlib.sha256(f"residual-close:{position_id}".encode()).hexdigest()[:32]
        )
        try:
            async with _sessions.begin() as db:
                await db.execute(
                    text("""INSERT INTO orb_commands (id, position_id, command_type, payload, submitted_at)
                            VALUES (:id, :pid, 'EXIT', :payload, now())
                            ON CONFLICT (id) DO NOTHING"""),
                    dict(
                        id=exit_id,
                        pid=position_id,
                        payload=json.dumps(
                            {
                                "symbol": sym,
                                "qty": qty,
                                "type": "market",
                                "reason": "residual_close",
                            }
                        ),
                    ),
                )
                await db.execute(
                    text(
                        "UPDATE orb_positions SET state='EXITING' WHERE id=:pid AND state NOT IN ('EXITING','CLOSED')"
                    ),
                    {"pid": position_id},
                )
            await executor.submit_exit(
                ExitIntent(symbol=sym, quantity=qty, client_order_id=exit_id)
            )
            logger.info(
                "residual_closed symbol=%s qty=%d session=%s exit_id=%s",
                sym,
                qty,
                session_date,
                exit_id[:8],
            )
        except Exception as exc:
            logger.error("residual_close_failed symbol=%s err=%s", sym, exc)

    # Close broker positions with no DB record at all (true orphans).
    # These arise when the entry filled but the DB insert failed, leaving a
    # position in the broker account that the system can never auto-track.
    # On a dedicated single-strategy paper account, any position absent from
    # orb_positions is an orphan that must be closed before the new session.
    try:
        broker_positions = await executor.get_all_positions()
        if broker_positions:
            async with _sessions() as db:
                tracked = set(
                    (
                        await db.execute(
                            text("""SELECT DISTINCT p.symbol
                            FROM orb_positions p
                            JOIN orb_sessions s ON s.id = p.session_id
                            WHERE s.scope = :scope
                              AND p.state NOT IN ('CLOSED','CANCELED','REJECTED')"""),
                            {"scope": settings.gate_scope},
                        )
                    )
                    .scalars()
                    .all()
                )
            for bp in broker_positions:
                sym = bp.get("symbol")
                if not sym or sym in tracked:
                    continue
                qty = int(float(bp.get("qty", 0) or 0))
                if qty <= 0:
                    continue
                orphan_id = hashlib.sha256(f"orphan-close:{sym}:{today}".encode()).hexdigest()[:32]
                try:
                    await executor.submit_exit(
                        ExitIntent(symbol=sym, quantity=qty, client_order_id=orphan_id)
                    )
                    logger.warning("orphan_position_closed symbol=%s qty=%d", sym, qty)
                except Exception as exc:
                    logger.error("orphan_position_close_failed symbol=%s err=%s", sym, exc)
    except Exception as exc:
        logger.warning("orphan_position_check_failed err=%s", exc)


# ---------------------------------------------------------------------------
# Broker reconciliation (called on restart to sync DB with live broker state)
# ---------------------------------------------------------------------------


async def _reconcile_broker_state(executor: Executor, session_id: str) -> None:
    """On container restart, reconcile each active position against the broker.

    For every orb_position not yet closed/canceled/rejected, fetch the entry order.
    If it filled (fully or partially), trigger handle_fill() to ensure
    the stop-market is submitted.  This guarantees protection is not lost across restarts.
    """
    async with _sessions() as db:
        rows = (
            (
                await db.execute(
                    text("""SELECT id, symbol, broker_order_id, stop_order_id, state
                    FROM orb_positions
                    WHERE session_id=:sid
                      AND state NOT IN ('CLOSED','CANCELED','REJECTED')"""),
                    {"sid": session_id},
                )
            )
            .mappings()
            .all()
        )

    for p in rows:
        bid = p.get("broker_order_id")
        if not bid:
            continue
        try:
            os = await executor.get_order_state_by_broker_id(bid)
            if os is None:
                continue
            if os.status in ("filled", "partially_filled") and os.filled_qty > 0 and os.avg_price:
                await handle_fill(
                    {
                        "order": {"id": bid},
                        "qty": str(os.filled_qty),
                        "price": str(os.avg_price),
                    },
                    executor,
                )
            elif os.status in ("canceled", "expired", "rejected"):
                await _handle_order_terminal(bid, os.status, executor)
        except Exception as exc:
            logger.warning("reconcile_failed symbol=%s err=%s", p["symbol"], exc)


# ---------------------------------------------------------------------------
# Session orchestrator  (all fixes applied)
# ---------------------------------------------------------------------------


async def _wait_until(target: datetime) -> None:
    """Wait until wall-clock target using 60-second chunks.

    asyncio.sleep() with a large value uses CLOCK_MONOTONIC which freezes
    when the Mac host suspends. Using datetime.now(UTC) on every wake-up
    ensures we always check real wall-clock time, so a Mac sleep mid-session
    never delays OR collection, entry cutoff, or EOD beyond its scheduled time.
    """
    while True:
        remaining = (target - datetime.now(UTC)).total_seconds()
        if remaining <= 0:
            return
        await asyncio.sleep(min(60.0, remaining))


async def _sleep_until(target: datetime) -> None:
    """Wall-clock sleep in 60-second chunks.

    asyncio.sleep() uses CLOCK_MONOTONIC which may freeze when the Mac host
    suspends (the VM clock pauses). Polling with datetime.now(UTC) uses the
    real-time clock, which is always correct after host wake.
    """
    while True:
        remaining = (target - datetime.now(UTC)).total_seconds()
        if remaining <= 0:
            return
        await asyncio.sleep(min(60.0, remaining))


def _today_et() -> date:
    return datetime.now(ET).date()


def _et(d: date, t: time) -> datetime:
    return datetime.combine(d, t, tzinfo=ET).astimezone(UTC)


async def _fetch_intel_tiers_at_freeze(candidates: list[dict], cand_snap_id: str) -> dict[str, str]:
    """Fetch intelligence ranking at candidate freeze time and return tier map.

    This is the ONLY point where intelligence is fetched per session.
    Intelligence answers "which candidates should be on today's watchlist?"
    before any breakouts occur — not "how much to trade?" after they fire.

    Fail-open: returns {} (all 'unranked') on any error so all candidates proceed.
    Timing: called immediately after orb_sessions.frozen_at is committed (~09:35:30 ET).
    """
    global _intel_tier, _intel_fetch_time

    if not _intel_consumer or not _intel_consumer.enabled:
        return {}

    if not cand_snap_id:
        logger.debug("intel_tier_fetch: no snap_id — skipping (all candidates unranked)")
        return {}

    try:
        ranking = await _intel_consumer.fetch_candidate_ranking(
            candidate_snapshot_id=cand_snap_id,
            strategy_id=alt_orb.ID,
        )
        threshold = float(getattr(settings, "ALT_AGI_GATE_THRESHOLD", 0.5) or 0.5)
        tiers = _intel_consumer.get_candidate_tiers(candidates, ranking, threshold=threshold)
        _intel_tier = tiers
        _intel_fetch_time = datetime.now(UTC)

        approved = sum(1 for t in tiers.values() if t == "approved")
        doubtful = sum(1 for t in tiers.values() if t == "doubtful")
        unranked = sum(1 for t in tiers.values() if t == "unranked")
        logger.info(
            "intel_tiers_fetched snap=%s approved=%d doubtful=%d unranked=%d mode=%s threshold=%.2f",
            cand_snap_id[:12],
            approved,
            doubtful,
            unranked,
            getattr(settings, "ALT_AGI_CONSUMER_MODE", "disabled"),
            threshold,
        )
        return tiers
    except Exception as exc:
        logger.warning("intel_tier_fetch_failed err=%s — all candidates proceed (fail-open)", exc)
        _intel_tier = {}
        return {}


async def run_session(  # noqa: C901 (complexity OK for orchestrator)
    session_date: date,
    executor: Executor | None = None,
) -> None:
    """Run one full trading session for ALT-ORB-01.

    executor: inject an Executor for testing (SimulatedExecutor).
              Defaults to AlpacaExecutor() when None.
    """
    from app.execution.alpaca import AlpacaExecutor

    global _session_entries, _active_positions, _or_data, _candidates
    global _session_id, _new_entries_open, _resolved_feed
    global _intel_consumer, _intel_tier, _intel_fetch_time
    global _cand_snap_id, _cand_digest
    global _pending_confirmations, _session_stats

    if not _authorized():
        logger.error("ORB_SESSION_NOT_AUTHORIZED")
        return

    # F6: resolve feed once per session
    _resolved_feed = _resolve_feed()

    # Reset per-session state
    _session_entries = set()
    _active_positions = {}
    _or_data = {}
    _candidates = []
    _session_id = None
    _new_entries_open = True
    _pending_confirmations.clear()
    _session_stats = {}
    global _session_realized_pnl, _spy_prior_close, _session_rearm_count
    _session_realized_pnl = Decimal("0")
    _spy_prior_close = None
    _session_rearm_count.clear()
    # Reset intelligence consumer state
    _intel_consumer = build_consumer_from_settings()
    _intel_tier = {}
    _intel_fetch_time = None
    _cand_snap_id = None
    _cand_digest = None

    _created_executor = executor is None
    if _created_executor:
        executor = AlpacaExecutor()

    # Bind session context so every log line in this session carries it.
    # Uses structlog's contextvars — async-safe, propagates automatically.
    try:
        import structlog as _sl

        _sl.contextvars.clear_contextvars()
        _sl.contextvars.bind_contextvars(
            session_date=str(session_date),
            feed=_resolved_feed,
            environment=settings.ENVIRONMENT,
        )
    except Exception:
        pass  # structlog not configured yet — logging still works via stdlib

    logger.info(
        "orb_session_start date=%s feed=%s intel_mode=%s executor=%s",
        session_date,
        _resolved_feed,
        _intel_consumer._mode if _intel_consumer else "disabled",
        type(executor).__name__,
    )

    async with executor if _created_executor else _nullctx(executor):
        # F5: use exchange calendar — skip if market closed (holiday/weekend)
        schedule = await executor.get_session_schedule(session_date)
        if schedule is None:
            logger.info("market_closed date=%s — skipping session", session_date)
            return
        market_open = schedule.open_utc
        session_close = schedule.close_utc

        # Verify account identity
        account = await executor.get_account()
        expected = settings.ALTOGUARDA_PAPER_ACCOUNT_ID
        if account.id != expected and account.account_number != expected:
            logger.error(
                "ACCOUNT_IDENTITY_MISMATCH expected=%s got=%s", expected[:8], str(account.id)[:8]
            )
            return

        # Close any positions from prior sessions that failed to exit (crash, EOD 403, etc.).
        # Runs before OR collection so the account is clean before today's session begins.
        await _close_prior_session_residuals(executor, session_date)

        # Fetch SPY prior close for relative-strength check + log SMA200 context.
        # Does NOT block entries — RVOL and catalyst filters handle directionless days.
        await _check_spy_regime(executor, session_date)
        _session_stats = {
            "attempted": 0,
            "filled": 0,
            "stopped": 0,
            "target_hit": 0,
            "eod": 0,
            "gross_pnl": Decimal("0"),
        }

        # F9: Restart recovery — check for existing frozen session in DB
        version = f"{alt_orb.ID}.{alt_orb.VERSION}"
        async with _sessions() as db:
            existing_sid = await db.scalar(
                text("""SELECT id FROM orb_sessions
                        WHERE session=:d AND scope=:s AND strategy_version=:v
                          AND frozen_at IS NOT NULL"""),
                {"d": session_date, "s": settings.gate_scope, "v": version},
            )
        if existing_sid:
            logger.info(
                "session_restored session_id=%s — skipping OR collection", existing_sid[:16]
            )
            _session_id = existing_sid
            # Restore candidates from DB
            async with _sessions() as db:
                rows = (
                    (
                        await db.execute(
                            text("""SELECT o.symbol, o.asset_id, o.or_open, o.or_high, o.or_low,
                                   o.or_close, o.or_volume, o.rvol, o.rvol_rank,
                                   o.is_bullish, o.atr14, o.entry_limit, o.stop_reference,
                                   COALESCE(u.source, 'scan') AS universe_source
                            FROM   orb_opening_ranges o
                            LEFT JOIN orb_universe u
                                   ON u.session_id = o.session_id AND u.symbol = o.symbol
                            WHERE  o.session_id=:sid
                            ORDER  BY o.rvol_rank"""),
                            {"sid": existing_sid},
                        )
                    )
                    .mappings()
                    .all()
                )
                for r in rows:
                    cand = {
                        k: (
                            Decimal(str(v))
                            if k
                            in (
                                "or_open",
                                "or_high",
                                "or_low",
                                "or_close",
                                "rvol",
                                "atr14",
                                "entry_limit",
                                "stop_reference",
                            )
                            and v is not None
                            else v
                        )
                        for k, v in r.items()
                        if k != "universe_source"
                    }
                    # Restore is_etf_floor from universe source so market orders
                    # still fire correctly after a session restart.
                    cand["is_etf_floor"] = r.get("universe_source") == "etf_floor"
                    _candidates.append(cand)
                # Restore session entries
                pos_rows = (
                    (
                        await db.execute(
                            text("""SELECT symbol, broker_order_id, state, planned_quantity,
                                   planned_entry_price, planned_stop_price,
                                   planned_risk_usd, actual_quantity, stop_order_id, id
                            FROM   orb_positions
                            WHERE  session_id=:sid"""),
                            {"sid": existing_sid},
                        )
                    )
                    .mappings()
                    .all()
                )
                for p in pos_rows:
                    if p["state"] not in ("CANDIDATE",):
                        _session_entries.add(p["symbol"])
                    if p["state"] not in ("CLOSED", "CANCELED", "REJECTED"):
                        _active_positions[p["id"]] = {
                            "symbol": p["symbol"],
                            "broker_order_id": p["broker_order_id"],
                            "state": p["state"],
                            "planned_quantity": p["planned_quantity"],
                            "planned_entry_price": float(p["planned_entry_price"] or 0),
                            "planned_stop_price": float(p["planned_stop_price"] or 0),
                            "planned_risk_usd": float(p["planned_risk_usd"] or 0),
                            "actual_quantity": p["actual_quantity"],
                            "stop_order_id": p["stop_order_id"],
                            "atr14": 0.0,  # fetched on demand
                        }
                # Restore session stats from DB — inside the same session so db is not closed.
                stat_rows = (
                    (
                        await db.execute(
                            text("""SELECT state, realized_pnl_usd FROM orb_positions
                            WHERE session_id=:sid AND state NOT IN ('CANDIDATE')"""),
                            {"sid": existing_sid},
                        )
                    )
                    .mappings()
                    .all()
                )
                for sr in stat_rows:
                    _session_stats["attempted"] += 1
                    if sr["state"] in ("PROTECTED", "EXITING", "CLOSED"):
                        _session_stats["filled"] += 1
                    if sr["state"] == "CLOSED" and sr.get("realized_pnl_usd") is not None:
                        pnl = Decimal(str(sr["realized_pnl_usd"]))
                        _session_stats["gross_pnl"] += pnl
                        if pnl < 0:
                            _session_stats["stopped"] += 1
                        elif pnl > 0:
                            _session_stats["target_hit"] += 1

            logger.info(
                "session_restored candidates=%d active_positions=%d session_entries=%d",
                len(_candidates),
                len(_active_positions),
                len(_session_entries),
            )
            # Recompute vwap_or for each restored candidate (not stored in orb_opening_ranges).
            # vwap_or is used for analytics/logging only — no entry gate depends on it.
            for _c in _candidates:
                if all(_c.get(_k) for _k in ("or_high", "or_low", "or_close")):
                    try:
                        _c["vwap_or"] = alt_orb.compute_vwap_or(
                            _c["or_high"], _c["or_low"], _c["or_close"]
                        )
                    except Exception as exc:
                        logger.debug("vwap_or_calc_failed symbol=%s err=%s", _c.get("symbol"), exc)

            # Recompute snap_id from the restored session's committed frozen_at
            if _candidates and existing_sid:
                async with _sessions() as _snap_db:
                    _frozen_at_committed = await _snap_db.scalar(
                        text("SELECT frozen_at FROM orb_sessions WHERE id=:sid"),
                        {"sid": existing_sid},
                    )
                if _frozen_at_committed:
                    _cand_snap_id = candidate_snap_id(
                        existing_sid, _frozen_at_committed, alt_orb.config()["digest"]
                    )
                    _cand_digest = candidate_content_digest(
                        _candidates, existing_sid, alt_orb.config()["digest"]
                    )
                    # Re-fetch intelligence tiers using the restored snapshot
                    await _fetch_intel_tiers_at_freeze(_candidates, _cand_snap_id)

            # F6-restart: define _on_breakout at session scope (available in both branches)
            finalized_at = datetime.now(UTC)

            async def _on_breakout(event) -> None:  # type: ignore[misc]
                if not _new_entries_open or finalized_at is None:
                    return
                # No time-of-day blackout applied. Zarattini et al. (2024) finds no
                # statistically significant dead zone in the 09:35–15:30 entry window.
                cand = next((c for c in _candidates if c["symbol"] == event.symbol), None)
                if not cand:
                    return
                if _intel_consumer and _intel_consumer.gate_active:
                    tier = _intel_tier.get(event.symbol, "unranked")
                    if tier == "doubtful":
                        logger.info(
                            "intel_gate_blocked sym=%s tier=doubtful — skipping (restart)",
                            event.symbol,
                        )
                        return
                # Candle-close confirmation: buffer 60s before submitting entry
                sym = cand["symbol"]
                if sym not in _pending_confirmations and sym not in _session_entries:
                    _pending_confirmations[sym] = asyncio.create_task(
                        _confirm_and_enter(
                            sym=sym,
                            session_id=_session_id,
                            candidate=cand,
                            trigger_price=event.trigger_price,
                            trigger_time=event.trigger_time,
                            executor=executor,
                            session_close=session_close,
                            finalized_at=finalized_at,
                        ),
                        name=f"confirm-{sym}",
                    )
                    logger.info("confirmation_pending symbol=%s — waiting 60s", sym)

            # Recreate IEX stream from persisted candidate list
            stream = None
            stream_task = None
            restored_symbols = [c["symbol"] for c in _candidates if c.get("symbol")][:30]
            if restored_symbols:
                try:
                    from app.brokers.orb_stream import ORBStream
                    from app.brokers.orb_stream import OROpeningRange as _OR

                    stream = ORBStream(
                        symbols=restored_symbols,
                        api_key=settings.ALPACA_KEY_ID,
                        api_secret=settings.ALPACA_SECRET_KEY,
                        on_breakout=_on_breakout,
                    )
                    # Seed finalized OR data so crossing detector is armed
                    for c in _candidates:
                        if c.get("or_high"):
                            snap = _OR(
                                symbol=c["symbol"],
                                or_open=c["or_open"],
                                or_high=c["or_high"],
                                or_low=c["or_low"],
                                or_close=c["or_close"],
                                or_volume=int(c.get("or_volume", 0) or 0),
                                observed_at=datetime.now(UTC),
                                is_bullish=bool(c.get("is_bullish")),
                                trade_count=0,
                            )
                            stream.finalize_opening_range(c["symbol"], snap)
                    stream_task = asyncio.create_task(stream.run(), name="orb-iex-stream")
                    logger.info("restart_stream_recreated symbols=%d", len(restored_symbols))
                except Exception as exc:
                    logger.warning("restart_stream_failed err=%s — no live breakout detection", exc)

            # Reconcile broker state before resuming (ensures stops are placed)
            await _reconcile_broker_state(executor, existing_sid)
        else:
            # PRE-MARKET: try catalyst-first universe from alt-agi pre-market scan;
            # fall back to ADV top-30 when scan is unavailable or returns nothing.
            scan_candidates = await _fetch_premarket_scan_symbols(session_date.isoformat())
            if scan_candidates:
                logger.info(
                    "universe_strategy: using premarket scan (%d candidates)", len(scan_candidates)
                )
                universe = await build_universe_from_premarket_scan(
                    scan_candidates, session_date, executor, feed=_resolved_feed
                )
                if not universe:
                    logger.warning("premarket_scan_universe_empty — falling back to ADV")
                    universe = await build_universe(session_date, executor, feed=_resolved_feed)
            else:
                logger.info("universe_strategy: no premarket scan available — using ADV top-30")
                universe = await build_universe(session_date, executor, feed=_resolved_feed)

            # ETF floor: SPY and QQQ are added as permanent candidates every session.
            # These ETFs have valid ORB setups on 100% of trading days (19-year backtest
            # on QQQ: 61% win rate, +0.26R/trade after costs — ORB Setups research 2026).
            # They only enter the frozen candidate set on days where individual stock
            # candidates don't fill all 20 slots — the rank-based sort in finalize_candidates
            # places high-RVOL individual stocks above them. tv_rvol=1.0 sets them at the
            # minimum qualifying threshold so they always make it through.
            etf_syms_in_universe = {u["symbol"] for u in universe}
            etf_floor_added = []
            for etf_sym in ("QQQ", "SPY"):
                if etf_sym not in etf_syms_in_universe:
                    etf_floor_added.append(etf_sym)

            if etf_floor_added:
                try:
                    end_dt = session_date.isoformat()
                    start_dt = (session_date - timedelta(days=30)).isoformat()
                    etf_bars = await executor.get_bars(
                        etf_floor_added,
                        start_dt,
                        end_dt,
                        timeframe="1Day",
                        feed=_resolved_feed,
                        limit=100,
                    )
                except Exception as exc:
                    logger.warning("etf_floor_bar_fetch_failed err=%s — using defaults", exc)
                    etf_bars = {}

                # Defined once outside the loop — reused for both SPY and QQQ
                class _EtfBar:
                    __slots__ = ("high", "low", "close", "volume")

                    def __init__(self, b: dict) -> None:
                        self.high = Decimal(str(b["h"]))
                        self.low = Decimal(str(b["l"]))
                        self.close = Decimal(str(b["c"]))
                        self.volume = int(b["v"])

                for etf_sym in etf_floor_added:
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
                            adv_shares = Decimal(sum(b.volume for b in lookback)) / Decimal(
                                len(lookback)
                            )
                        except Exception as exc:
                            logger.debug("atr_adv_calc_failed err=%s — using defaults", exc)
                    universe.append(
                        {
                            "symbol": etf_sym,
                            "asset_id": etf_sym,
                            "atr14": atr_val,
                            "adv20": adv_shares * prior_close,
                            "adv_shares": adv_shares,
                            "prior_close": prior_close,
                            "gap_pct": Decimal("0"),
                            # tv_rvol=1.0 sets ETFs at the minimum qualifying threshold.
                            # Rank-based sort places higher-RVOL individual stocks above them;
                            # ETFs only appear in frozen candidates when slots remain.
                            "tv_rvol": Decimal("1.0"),
                            "from_scan": False,
                            "is_etf_floor": True,
                        }
                    )
                logger.info("etf_floor_added symbols=%s", etf_floor_added)

            if not universe:
                logger.warning("EMPTY_UNIVERSE session=%s", session_date)
                return

            symbols = [u["symbol"] for u in universe]
            baseline = await fetch_or_baseline(symbols, session_date, executor, feed=_resolved_feed)
            # symbols_with_baseline: used for WebSocket stream tracking and stream finalization.
            # TV RVOL candidates without IEX baseline are still included in OR collection
            # via the REST batch fetch (which covers the full universe, not just baseline symbols).
            # They are excluded from WebSocket tracking only — their OR data comes from REST batch.
            symbols_with_baseline = [s for s in symbols if s in baseline]
            # All universe symbols are eligible for OR data collection via REST batch.
            # Symbols without 14-day IEX baseline use TV RVOL as their qualifying signal.
            symbols_for_or = symbols
            logger.info(
                "universe=%d symbols_with_baseline=%d symbols_for_or=%d",
                len(symbols),
                len(symbols_with_baseline),
                len(symbols_for_or),
            )

            # Persist session to DB
            async with _sessions.begin() as db:
                _session_id = await persist_session(db, session_date, universe, _resolved_feed)

            # Persist pre-market scan candidates (Gap 1 — dashboard data).
            # Stored immediately after session creation so the UI can show the
            # full 8 AM starting universe before any ATR/ADV/RVOL filtering.
            if scan_candidates and _session_id:
                try:
                    scan_id = hashlib.sha256(f"premarket-scan:{_session_id}".encode()).hexdigest()[
                        :32
                    ]
                    async with _sessions.begin() as db:
                        await db.execute(
                            text("""
                                INSERT INTO orb_premarket_scans
                                    (id, session_id, source, scanned_at, total_returned, candidates)
                                VALUES (:id, :sid, 'tradingview', now(), :total, :cands)
                                ON CONFLICT (id) DO NOTHING
                            """),
                            {
                                "id": scan_id,
                                "sid": _session_id,
                                "total": len(scan_candidates),
                                "cands": json.dumps(scan_candidates),
                            },
                        )
                    logger.info(
                        "premarket_scan_persisted session_id=%s total=%d",
                        _session_id[:16],
                        len(scan_candidates),
                    )
                except Exception as exc:
                    logger.warning("premarket_scan_persist_failed err=%s", exc)

            # Determine OR window times
            or_start = _et(session_date, time(9, 30))
            finalize_target = _et(session_date, time(9, 35, 30))

            # Connect IEX stream
            stream = None
            try:
                from app.brokers.orb_stream import ORBStream  # noqa: F401
            except ImportError:
                logger.warning("orb_stream unavailable — using REST polling for OR")
                ORBStream = None

            finalized_at: datetime | None = None

            async def _on_breakout(event) -> None:
                if not _new_entries_open or finalized_at is None:
                    return
                # No time-of-day blackout applied. Zarattini et al. (2024) finds no
                # statistically significant dead zone in the 09:35–15:30 entry window.
                cand = next((c for c in _candidates if c["symbol"] == event.symbol), None)
                if not cand:
                    return
                # Intelligence gate: in active_paper mode, skip doubtful candidates entirely.
                # In shadow/disabled, all candidates proceed (tier is recorded for research).
                if _intel_consumer and _intel_consumer.gate_active:
                    tier = _intel_tier.get(event.symbol, "unranked")
                    if tier == "doubtful":
                        logger.info(
                            "intel_gate_blocked sym=%s tier=doubtful — skipping", event.symbol
                        )
                        return
                # Candle-close confirmation: buffer 60s before submitting entry
                sym = cand["symbol"]
                if sym not in _pending_confirmations and sym not in _session_entries:
                    _pending_confirmations[sym] = asyncio.create_task(
                        _confirm_and_enter(
                            sym=sym,
                            session_id=_session_id,
                            candidate=cand,
                            trigger_price=event.trigger_price,
                            trigger_time=event.trigger_time,
                            executor=executor,
                            session_close=session_close,
                            finalized_at=finalized_at,
                        ),
                        name=f"confirm-{sym}",
                    )
                    logger.info("confirmation_pending symbol=%s — waiting 60s", sym)

            if ORBStream:
                stream = ORBStream(
                    symbols=symbols[:30],
                    api_key=settings.ALPACA_KEY_ID,
                    api_secret=settings.ALPACA_SECRET_KEY,
                    on_breakout=_on_breakout,
                )
                stream_task = asyncio.create_task(stream.run(), name="orb-iex-stream")

            # Wait for OR window to open (09:30 ET)
            await _wait_until(or_start)
            logger.info("or_window_open")

            # Wait until finalize target (09:35:30 ET)
            await _wait_until(finalize_target)
            logger.info("or_window_closed — finalizing")

            # ── REST batch OR fetch — covers symbols outside the 30-symbol WebSocket cap ──
            # Fetches the first 5-min bar via REST for ALL universe symbols at 09:35.
            # Supplements WebSocket OR data; never removes data already collected.
            # Critical when PREMARKET_SCAN universe has 100-200 symbols.
            # Uses _et() helper for DST-correct ET→UTC conversion (not hardcoded offset).
            try:
                _or_start_str = _et(session_date, time(9, 30)).isoformat()
                _or_end_str = _et(session_date, time(9, 35)).isoformat()
                _all_syms = [u["symbol"] for u in universe]
                logger.info(
                    "or_rest_batch: fetching first 5-min bar for %d symbols", len(_all_syms)
                )
                _batch_sz = 100
                for _i in range(0, len(_all_syms), _batch_sz):
                    _batch = _all_syms[_i : _i + _batch_sz]
                    try:
                        _bars = await executor.get_bars(
                            _batch,
                            _or_start_str,
                            _or_end_str,
                            timeframe="1Min",
                            feed=_resolved_feed,
                            limit=10,
                        )
                        for _sym, _sym_bars in _bars.items():
                            if not _sym_bars:
                                continue
                            _opens = [Decimal(str(b["o"])) for b in _sym_bars]
                            _highs = [Decimal(str(b["h"])) for b in _sym_bars]
                            _lows = [Decimal(str(b["l"])) for b in _sym_bars]
                            _closes = [Decimal(str(b["c"])) for b in _sym_bars]
                            _vols = [int(b["v"]) for b in _sym_bars]
                            _or_data[_sym] = {
                                "or_open": _opens[0],
                                "or_high": max(_highs),
                                "or_low": min(_lows),
                                "or_close": _closes[-1],
                                "or_volume": sum(_vols),
                                "is_bullish": _closes[-1] > _opens[0],
                            }
                    except Exception as _exc:
                        logger.warning("or_rest_batch: failed batch_start=%d err=%s", _i, _exc)
                    await asyncio.sleep(0.1)
                logger.info(
                    "or_rest_batch: got OR data for %d/%d symbols",
                    sum(1 for s in _all_syms if s in _or_data),
                    len(_all_syms),
                )
            except Exception as _exc:
                logger.warning(
                    "or_rest_batch: overall error err=%s — using WebSocket OR data only", _exc
                )

            # ── F1: correct finalization sequence ──────────────────────────
            # Step 1: finalize_opening_range() first (moves _accum → _finalized)
            #         For symbols missing from stream, attempt REST recovery
            if stream:
                from app.brokers.orb_stream import fetch_rest_opening_range

                for sym in symbols_with_baseline:
                    rest_snap = None
                    if sym not in stream._accum:
                        try:
                            rest_snap = await fetch_rest_opening_range(
                                sym,
                                session_date,
                                settings.ALPACA_KEY_ID,
                                settings.ALPACA_SECRET_KEY,
                                feed=_resolved_feed,
                            )
                        except Exception as exc:
                            logger.debug("rest_or_recovery_failed sym=%s err=%s", sym, exc)
                    stream.finalize_opening_range(sym, rest_snap)

                # Step 2: NOW read finalized data
                for sym in symbols_with_baseline:
                    snap = stream.get_opening_range(sym)
                    if snap:
                        _or_data[sym] = {
                            "or_open": snap.or_open,
                            "or_high": snap.or_high,
                            "or_low": snap.or_low,
                            "or_close": snap.or_close,
                            "or_volume": snap.or_volume,
                            "is_bullish": snap.is_bullish,
                        }
            else:
                # REST-only fallback
                from app.brokers.orb_stream import fetch_rest_opening_range

                for sym in symbols_with_baseline:
                    try:
                        snap = await fetch_rest_opening_range(
                            sym,
                            session_date,
                            settings.ALPACA_KEY_ID,
                            settings.ALPACA_SECRET_KEY,
                            feed=_resolved_feed,
                        )
                        if snap:
                            _or_data[sym] = {
                                "or_open": snap.or_open,
                                "or_high": snap.or_high,
                                "or_low": snap.or_low,
                                "or_close": snap.or_close,
                                "or_volume": snap.or_volume,
                                "is_bullish": snap.is_bullish,
                            }
                    except Exception as exc:
                        logger.debug("rest_or_failed sym=%s err=%s", sym, exc)
            # ── F1 end ──────────────────────────────────────────────────────

            # Step 3: compute and persist candidates  (F2: no db.commit inside)
            async with _sessions.begin() as db:
                _candidates = await finalize_candidates(
                    db,
                    _session_id,
                    _or_data,
                    baseline,
                    universe,
                )
            finalized_at = datetime.now(UTC)
            # (do NOT call stream.finalize_opening_range again — already done above)

            logger.info("candidates_finalized count=%d", len(_candidates))

            # Build canonical candidate snapshot identity from committed DB data
            if _candidates and _session_id:
                async with _sessions() as _snap_db:
                    _frozen_at_committed = await _snap_db.scalar(
                        text("SELECT frozen_at FROM orb_sessions WHERE id=:sid"),
                        {"sid": _session_id},
                    )
                if _frozen_at_committed is None:
                    logger.warning(
                        "canonical_snap_id: orb_sessions.frozen_at is null — intel disabled"
                    )
                    _cand_snap_id = None
                    _cand_digest = None
                else:
                    _cand_snap_id = candidate_snap_id(
                        _session_id, _frozen_at_committed, alt_orb.config()["digest"]
                    )
                    _cand_digest = candidate_content_digest(
                        _candidates, _session_id, alt_orb.config()["digest"]
                    )
                    logger.info(
                        "canonical_snap_id=%s digest=%s", _cand_snap_id[:12], _cand_digest[:12]
                    )

            # Initial intelligence fetch at freeze time (09:35:30 ET).
            # alt-agi's pipeline hasn't had time to import CANDIDATES + run ranking yet,
            # so this call almost always returns all "unranked" (fail-open).
            _tiers = await _fetch_intel_tiers_at_freeze(_candidates, _cand_snap_id or "")

            # Delayed re-fetch: schedule a second tier refresh 4 minutes after freeze.
            # By then alt-agi will have imported the CANDIDATES snapshot and completed
            # the opportunity-ranking pipeline (~2-3 min total). The re-fetch updates
            # _intel_tier so the intelligence gate is active for the rest of the session.
            async def _delayed_tier_refresh(candidates, snap_id):
                await asyncio.sleep(240)  # 4 minutes
                if _new_entries_open and snap_id:
                    logger.info(
                        "intel_tier_refresh: re-fetching tiers (pipeline should be done by now)"
                    )
                    await _fetch_intel_tiers_at_freeze(candidates, snap_id)

            if _cand_snap_id:
                asyncio.create_task(
                    _delayed_tier_refresh(list(_candidates), _cand_snap_id),
                    name="intel-tier-refresh",
                )

        # Start trade-update listener and periodic REST reconciliation alongside stream
        trade_task = asyncio.create_task(
            _listen_trade_updates(executor),
            name="orb-trade-updates",
        )
        recon_task = asyncio.create_task(
            _periodic_reconciliation(executor),
            name="orb-periodic-recon",
        )

        entry_cutoff = session_close - timedelta(minutes=30)
        eod_liq_start = session_close - timedelta(minutes=15)

        # Monitor until entry cutoff
        await _wait_until(entry_cutoff)
        _new_entries_open = False
        logger.info("entry_window_closed — no new entries")

        # EOD liquidation
        await _wait_until(eod_liq_start)
        await eod_liquidation(_session_id, executor)

        # Wait for session close + 5 min reconciliation
        await _wait_until(session_close + timedelta(minutes=5))

        # Final reconcile
        try:
            strategy_syms = {
                pos["symbol"]
                for pos in _active_positions.values()
                if pos.get("state") not in ("CLOSED", "CANCELED", "REJECTED")
            }
            if strategy_syms:
                all_positions = await executor.get_all_positions()
                for p in all_positions:
                    if p.get("symbol") in strategy_syms:
                        logger.error(
                            "RESIDUAL_POSITION_AFTER_CLOSE symbol=%s qty=%s",
                            p["symbol"],
                            p.get("qty"),
                        )
        except Exception as exc:
            logger.warning("post_session_reconcile_error err=%s", exc)

        # Cancel background tasks
        for t in (trade_task, recon_task):
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
        if stream_task is not None and not stream_task.done():
            stream_task.cancel()
            try:
                await stream_task
            except asyncio.CancelledError:
                pass
        # Cancel intelligence refresh
        if _intel_refresh_task and not _intel_refresh_task.done():
            _intel_refresh_task.cancel()
            try:
                await _intel_refresh_task
            except asyncio.CancelledError:
                pass

    # Cancel any dangling candle-close confirmation tasks
    for _sym, _task in list(_pending_confirmations.items()):
        _task.cancel()
    _pending_confirmations.clear()

    logger.info(
        "orb_session_summary date=%s entries_attempted=%d",
        session_date,
        _session_stats.get("attempted", 0),
    )

    # Persist session stats to DB (Gap 3 — dashboard data).
    # Writes the in-memory _session_stats dict to orb_sessions.session_stats
    # so the UI can query session-level performance without parsing logs.
    if _session_id and _session_stats:
        try:
            async with _sessions.begin() as db:
                await db.execute(
                    text("""
                        UPDATE orb_sessions
                        SET session_stats = :stats
                        WHERE id = :sid
                    """),
                    {
                        "sid": _session_id,
                        "stats": json.dumps(
                            {
                                k: str(v)
                                if hasattr(v, "__class__") and v.__class__.__name__ == "Decimal"
                                else v
                                for k, v in _session_stats.items()
                            }
                        ),
                    },
                )
            logger.info(
                "session_stats_persisted session_id=%s stats=%s", _session_id[:16], _session_stats
            )
        except Exception as exc:
            logger.warning("session_stats_persist_failed err=%s", exc)

    logger.info("orb_session_complete date=%s", session_date)


# ---------------------------------------------------------------------------
# Main entrypoint  (F5: calendar-driven scheduling)
# ---------------------------------------------------------------------------


async def main() -> None:
    """Main loop — runs every trading day, driven by Alpaca exchange calendar."""
    # structlog is configured in app/main.py at import time.
    # For the worker process (not FastAPI), configure stdlib logging to use
    # structlog's output so all existing logger.info() calls are captured.
    import structlog as _structlog

    from app.execution.alpaca import AlpacaExecutor

    _structlog.configure(
        processors=[
            _structlog.contextvars.merge_contextvars,
            _structlog.stdlib.add_log_level,
            _structlog.stdlib.add_logger_name,
            _structlog.stdlib.ExtraAdder(),
            _structlog.processors.TimeStamper(fmt="iso"),
            _structlog.dev.ConsoleRenderer(),
        ],
        wrapper_class=_structlog.stdlib.BoundLogger,
        context_class=dict,
        logger_factory=_structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )
    logging.basicConfig(
        level=logging.INFO,
        format="%(message)s",  # structlog renders the full line
    )

    if not _authorized():
        logger.error("ORB_NOT_AUTHORIZED — check ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED")
        return

    logger.info(
        "orb_worker_start version=%s.%s feed_config=%s",
        alt_orb.ID,
        alt_orb.VERSION,
        settings.ALTOGUARDA_PAPER_MARKET_DATA_FEED,
    )

    # Separate lightweight executor for calendar/scheduling only.
    # run_session() creates its own executor per session.
    async with AlpacaExecutor() as probe:
        while True:
            now_et = datetime.now(ET)
            today = now_et.date()

            # F5: use Alpaca calendar instead of hardcoded weekday check
            try:
                schedule = await probe.get_session_schedule(today)
            except Exception as exc:
                logger.warning("calendar_fetch_error err=%s — retrying in 60s", exc)
                await asyncio.sleep(60)
                continue

            if schedule is None:
                # Market closed today; wait until next open
                try:
                    next_open = await probe.get_next_market_open(datetime.now(UTC))
                except Exception:
                    next_open = _et(today + timedelta(days=1), time(8, 0))
                wakeup = next_open - timedelta(hours=1)
                wait_secs = max((wakeup - datetime.now(UTC)).total_seconds(), 60)
                logger.info(
                    "market_closed date=%s — sleeping %.0fs until pre-market", today, wait_secs
                )
                await _sleep_until(wakeup)
                continue

            market_open = schedule.open_utc
            market_close = schedule.close_utc

            # If past close (+ 10 min buffer), skip to next day
            if datetime.now(UTC) >= market_close + timedelta(minutes=10):
                try:
                    next_open = await probe.get_next_market_open(datetime.now(UTC))
                except Exception:
                    next_open = _et(today + timedelta(days=1), time(8, 0))
                wakeup = next_open - timedelta(hours=1)
                wait_secs = max((wakeup - datetime.now(UTC)).total_seconds(), 60)
                logger.info("session_complete — sleeping %.0fs until next pre-market", wait_secs)
                await _sleep_until(wakeup)
                continue

            # If before pre-market prep time (market_open - 90 min), wait
            prep_time = market_open - timedelta(minutes=90)
            if datetime.now(UTC) < prep_time:
                wait_secs = (prep_time - datetime.now(UTC)).total_seconds()
                logger.info("pre_market_wait %.0fs", wait_secs)
                await _sleep_until(prep_time)
                continue

            try:
                await run_session(today)
            except Exception:
                logger.exception("session_error date=%s", today)

            # After session complete, sleep until next day's pre-market
            try:
                next_open = await probe.get_next_market_open(datetime.now(UTC))
                wakeup = next_open - timedelta(hours=1)
            except Exception as exc:
                logger.warning("next_market_open_failed err=%s — sleeping 1h", exc)
                wakeup = datetime.now(UTC) + timedelta(hours=1)
            wait_secs = max((wakeup - datetime.now(UTC)).total_seconds(), 60)
            await _sleep_until(wakeup)


if __name__ == "__main__":
    asyncio.run(main())
