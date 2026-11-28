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
import hashlib
import json
import logging
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, ROUND_DOWN, localcontext
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.config import settings
from app.database import async_session_factory as _sessions
from app.research import alt_orb
from app.research import orb_portfolio
from app.services import strategy_catalog as catalog
from app.services.intelligence_consumer import (
    IntelligenceConsumer, build_consumer_from_settings, record_attribution,
)
from app.services.orb_snapshot import candidate_snap_id, candidate_content_digest

ET = ZoneInfo("America/New_York")
logger = logging.getLogger(__name__)

PAPER_BASE = "https://paper-api.alpaca.markets"
DATA_BASE  = "https://data.alpaca.markets"

# ---------------------------------------------------------------------------
# Per-session mutable state  (reset at start of each session)
# ---------------------------------------------------------------------------
_session_entries: set[str]       = set()   # symbols with an accepted entry
_active_positions: dict[str, dict] = {}    # position_id → position dict (local mirror)
_or_data: dict[str, dict]        = {}      # symbol → finalized OR snapshot
_candidates: list[dict]          = []      # top-20 frozen list
_session_id: str | None          = None
_new_entries_open: bool          = True
_resolved_feed: str              = "iex"   # F6: resolved at session start

# Intelligence consumer state (reset each session, never blocks execution path)
_intel_consumer: "IntelligenceConsumer | None" = None
_intel_cache: "dict | None"      = None   # validated CandidateRanking or None
_intel_cache_snap_id: "str | None" = None # snapshot ID cache was built for
_intel_refresh_task: "asyncio.Task | None" = None  # background refresh
_cand_snap_id: "str | None"      = None   # canonical candidate snapshot ID (from committed frozen_at)
_cand_digest: "str | None"       = None   # canonical candidate content digest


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
        (s.ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED,  "AUTONOMOUS_APPROVED_FALSE"),
        (s.ENVIRONMENT == "paper",                "ENVIRONMENT_NOT_PAPER"),
        (s.TRADING_MODE.value == "PAPER",         "TRADING_MODE_NOT_PAPER"),
        (bool(s.ALTOGUARDA_PAPER_ACCOUNT_ID),     "PAPER_ACCOUNT_ID_MISSING"),
        (bool(s.ALPACA_KEY_ID),                   "ALPACA_KEY_MISSING"),
        (bool(s.ALPACA_SECRET_KEY),               "ALPACA_SECRET_MISSING"),
        (not s.ALTOGUARDA_LIVE_EXECUTION_ENABLED, "LIVE_EXECUTION_ENABLED"),
    ]
    for ok, reason in checks:
        if not ok:
            logger.warning("ORB_AUTHORIZATION_FAILED reason=%s", reason)
            return False
    return True


# ---------------------------------------------------------------------------
# HTTP client helpers
# ---------------------------------------------------------------------------

def _alpaca_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        headers={
            "APCA-API-KEY-ID":     settings.ALPACA_KEY_ID,
            "APCA-API-SECRET-KEY": settings.ALPACA_SECRET_KEY,
        },
        timeout=httpx.Timeout(connect=5.0, read=15.0, write=5.0, pool=5.0),
    )


async def _get_account(client: httpx.AsyncClient) -> dict:
    r = await client.get(f"{PAPER_BASE}/v2/account")
    r.raise_for_status()
    d = r.json()
    return {
        "equity":         Decimal(str(d["equity"])),
        "cash":           Decimal(str(d["cash"])),
        "buying_power":   Decimal(str(d["buying_power"])),
        "account_number": d.get("account_number", ""),
        "id":             d.get("id", ""),
    }


async def _get_bars(
    client:    httpx.AsyncClient,
    symbols:   list[str],
    start:     str,
    end:       str,
    timeframe: str  = "1Day",
    feed:      str  = "iex",
    limit:     int  = 50,
) -> dict[str, list[dict]]:
    params: dict[str, Any] = {
        "symbols":   ",".join(symbols),
        "timeframe": timeframe,
        "start":     start,
        "end":       end,
        "feed":      feed,
        "limit":     limit,
        "sort":      "asc",
    }
    result: dict[str, list[dict]] = {s: [] for s in symbols}
    next_token: str | None = None
    while True:
        if next_token:
            params["page_token"] = next_token
        r = await client.get(f"{DATA_BASE}/v2/stocks/bars", params=params)
        if r.status_code == 429:
            await asyncio.sleep(1)
            continue
        r.raise_for_status()
        body = r.json()
        for sym, bars in body.get("bars", {}).items():
            result.setdefault(sym, []).extend(bars)
        next_token = body.get("next_page_token")
        if not next_token:
            break
    return result


# ---------------------------------------------------------------------------
# F5: Exchange calendar
# ---------------------------------------------------------------------------

async def _get_session_schedule(
    session_date: date,
    client:       httpx.AsyncClient,
) -> tuple[datetime, datetime] | None:
    """Return (market_open_utc, market_close_utc) or None if market is closed that day."""
    r = await client.get(
        f"{PAPER_BASE}/v2/calendar",
        params={"start": session_date.isoformat(), "end": session_date.isoformat()},
    )
    r.raise_for_status()
    calendars = r.json()
    if not calendars:
        logger.info("calendar_no_session date=%s", session_date)
        return None
    cal = calendars[0]
    # cal["open"] = "09:30", cal["close"] = "16:00"
    oh, om = map(int, cal["open"].split(":"))
    ch, cm = map(int, cal["close"].split(":"))
    open_dt  = _et(session_date, time(oh, om))
    close_dt = _et(session_date, time(ch, cm))
    return open_dt, close_dt


async def _next_market_open(client: httpx.AsyncClient) -> datetime:
    """Return the next market open datetime (UTC), looking ahead up to 10 days."""
    today = datetime.now(ET).date()
    end   = today + timedelta(days=10)
    r = await client.get(
        f"{PAPER_BASE}/v2/calendar",
        params={"start": today.isoformat(), "end": end.isoformat()},
    )
    r.raise_for_status()
    for cal in r.json():
        d       = date.fromisoformat(cal["date"])
        oh, om  = map(int, cal["open"].split(":"))
        open_dt = _et(d, time(oh, om))
        if open_dt > datetime.now(UTC):
            return open_dt
    return _et(end, time(9, 30))


# ---------------------------------------------------------------------------
# Universe construction  (F7: no 500-asset cap)
# ---------------------------------------------------------------------------

async def build_universe(
    session_date: date,
    client:       httpx.AsyncClient,
    feed:         str = "iex",
) -> list[dict]:
    """Build premarket universe: top-30 US common stocks by ADV.

    Filters: prior_close > $5, adv_shares >= 1_000_000, atr14 > $0.50.
    Returns top-30 by dollar ADV (IEX WebSocket limit for paper).
    ETFs, warrants, preferreds excluded via asset_class filter.
    """
    r = await client.get(
        f"{PAPER_BASE}/v2/assets",
        params={"status": "active", "asset_class": "us_equity"},
    )
    r.raise_for_status()
    assets = r.json()

    # Alpaca's us_equity class includes ETFs — there is no reliable type-field filter.
    # We exclude OTC and require tradable=true; ETF exclusion is UNVERIFIED per rule manifest.
    # This limitation is disclosed in the strategy config and logged below.
    common = [
        a for a in assets
        if a.get("tradable")
        and a.get("exchange") not in ("OTC",)
        and a.get("status") == "active"
        and a.get("class") == "us_equity"
    ]
    logger.info(
        "universe_assets_fetched total=%d tradable_us_equity=%d "
        "NOTE:ETF_EXCLUSION_UNVERIFIED_us_equity_includes_ETFs",
        len(assets), len(common),
    )

    # F7: process ALL common stocks, not capped at 500
    syms      = [a["symbol"] for a in common]
    end_dt    = session_date.isoformat()
    start_dt  = (session_date - timedelta(days=45)).isoformat()
    bar_data: dict[str, list[dict]] = {}

    batch_size = 100  # Alpaca allows up to 100 symbols per bars request
    for i in range(0, len(syms), batch_size):
        batch = syms[i: i + batch_size]
        try:
            bars = await _get_bars(
                client, batch, start_dt, end_dt,
                timeframe="1Day", feed=feed, limit=1000,
            )
            bar_data.update(bars)
        except Exception as exc:
            logger.warning("universe_bar_fetch_error batch_start=%d err=%s", i, exc)
        await asyncio.sleep(0.12)   # ~8 req/s — stay within rate limits

    asset_by_symbol = {a["symbol"]: a for a in common}
    universe: list[dict] = []

    for sym, bars in bar_data.items():
        if len(bars) < 15:
            continue
        try:
            class _Bar:
                __slots__ = ("high", "low", "close", "volume")
                def __init__(self, b: dict) -> None:
                    self.high   = Decimal(str(b["h"]))
                    self.low    = Decimal(str(b["l"]))
                    self.close  = Decimal(str(b["c"]))
                    self.volume = int(b["v"])

            bar_objs   = [_Bar(b) for b in bars]
            prior_close = bar_objs[-1].close
            atr_val     = alt_orb.atr14(bar_objs)
            lookback    = bar_objs[-20:]
            adv_shares  = Decimal(sum(b.volume for b in lookback)) / Decimal(len(lookback))
            adv_dollar  = Decimal(sum(b.close * b.volume for b in lookback)) / Decimal(len(lookback))

            if (prior_close <= Decimal("5")
                    or adv_shares < Decimal("1000000")
                    or atr_val    <= Decimal("0.50")):
                continue

            a = asset_by_symbol.get(sym)
            if not a:
                continue

            universe.append({
                "symbol":      sym,
                "asset_id":    a["id"],
                "atr14":       atr_val,
                "adv20":       adv_dollar,
                "adv_shares":  adv_shares,
                "prior_close": prior_close,
            })
        except Exception as exc:
            logger.debug("universe_filter_skip symbol=%s err=%s", sym, exc)

    universe.sort(key=lambda x: x["adv20"], reverse=True)
    universe = universe[:30]       # IEX cap: 30 WebSocket symbols
    for i, item in enumerate(universe):
        item["rank"] = i + 1

    logger.info(
        "universe_built session=%s eligible=%d selected=%d",
        session_date, len([s for s in bar_data if len(bar_data[s]) >= 15]), len(universe),
    )
    return universe


# ---------------------------------------------------------------------------
# Opening range baseline (14 prior sessions)
# ---------------------------------------------------------------------------

async def fetch_or_baseline(
    symbols:      list[str],
    session_date: date,
    client:       httpx.AsyncClient,
    feed:         str = "iex",
) -> dict[str, list[int]]:
    """Fetch 14 prior sessions of 09:30–09:35 opening volume per symbol."""
    end_dt   = session_date.isoformat()
    start_dt = (session_date - timedelta(days=35)).isoformat()
    result: dict[str, list[int]] = {}

    batch_size = 10
    for i in range(0, len(symbols), batch_size):
        batch = symbols[i: i + batch_size]
        try:
            bars = await _get_bars(
                client, batch,
                f"{start_dt}T09:30:00-05:00",
                f"{end_dt}T09:35:00-05:00",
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

    logger.info("or_baseline_fetched session=%s symbols_with_baseline=%d", session_date, len(result))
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
    universe:     list[dict],
    feed:         str,
) -> str:
    """Write orb_sessions and orb_universe rows; return session_id.
    F2: caller owns the transaction — do NOT call db.commit() here.
    """
    cfg           = alt_orb.config()
    config_digest = cfg["digest"]
    version       = f"{alt_orb.ID}.{alt_orb.VERSION}"
    scope         = settings.gate_scope
    sid           = _session_id_from(session_date, scope, version, config_digest)

    await db.execute(
        text("""
            INSERT INTO orb_sessions
                (id, session, strategy_version, config_digest, feed, scope, universe_count)
            VALUES (:id, :session, :version, :digest, :feed, :scope, :ucount)
            ON CONFLICT (id) DO NOTHING
        """),
        dict(id=sid, session=session_date, version=version, digest=config_digest,
             feed=feed, scope=scope, ucount=len(universe)),
    )
    for item in universe:
        await db.execute(
            text("""
                INSERT INTO orb_universe
                    (session_id, symbol, asset_id, atr14, adv20, prior_close, rank)
                VALUES (:sid, :symbol, :asset_id, :atr14, :adv20, :prior_close, :rank)
                ON CONFLICT (session_id, symbol) DO NOTHING
            """),
            dict(
                sid=sid, symbol=item["symbol"], asset_id=item["asset_id"],
                atr14=str(item["atr14"]), adv20=str(item["adv20"]),
                prior_close=str(item["prior_close"]), rank=item["rank"],
            ),
        )
    # F2: no db.commit() — caller's begin() will commit on successful exit
    logger.info("session_persisted id=%s session=%s", sid[:16], session_date)
    return sid


async def finalize_candidates(
    db,
    session_id:   str,
    or_snapshots: dict[str, dict],
    baseline:     dict[str, list[int]],
    universe:     list[dict],
) -> list[dict]:
    """Compute RVOL, freeze top-20, persist orb_opening_ranges.
    F2: caller owns the transaction — do NOT call db.commit() here.
    """
    universe_by_sym = {u["symbol"]: u for u in universe}
    candidates_raw: list[dict] = []

    for sym, snap in or_snapshots.items():
        if sym not in baseline or sym not in universe_by_sym:
            continue
        rv = alt_orb.rvol(snap["or_volume"], baseline[sym])
        if rv is None or rv < Decimal("1.0"):
            continue
        u         = universe_by_sym[sym]
        atr       = u["atr14"]
        or_high   = snap["or_high"]
        entry_lim = alt_orb.entry_limit_price(or_high, atr)
        stop_ref  = alt_orb.stop_reference_price(entry_lim or or_high, atr) if entry_lim else None
        candidates_raw.append({
            "symbol":         sym,
            "asset_id":       u["asset_id"],
            "or_open":        snap["or_open"],
            "or_high":        or_high,
            "or_low":         snap["or_low"],
            "or_close":       snap["or_close"],
            "or_volume":      snap["or_volume"],
            "rvol":           rv,
            "is_bullish":     snap["is_bullish"],
            "atr14":          atr,
            "entry_limit":    entry_lim,
            "stop_reference": stop_ref,
            "prior_close":    u["prior_close"],
        })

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
                id=or_id, sid=session_id, symbol=c["symbol"], asset_id=c["asset_id"],
                or_open=str(c["or_open"]),   or_high=str(c["or_high"]),
                or_low=str(c["or_low"]),     or_close=str(c["or_close"]),
                or_volume=c["or_volume"],
                rvol=str(c["rvol"]),         rvol_rank=c["rvol_rank"],
                is_bullish=c["is_bullish"],  atr14=str(c["atr14"]),
                entry_limit=str(c["entry_limit"])     if c["entry_limit"]    else None,
                stop_reference=str(c["stop_reference"]) if c["stop_reference"] else None,
                source=_resolved_feed,       # F6: resolved feed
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
    symbol:     str,
) -> tuple[Decimal, Decimal, Decimal]:
    """Return (open_risk_usd, gross_used_usd, symbol_used_usd) from authoritative DB state.
    F8: replaces process-local _active_positions scan that fails after restart.
    """
    rows = (
        await db.execute(
            text("""
                SELECT symbol, planned_entry_price, planned_quantity, planned_risk_usd
                FROM   orb_positions
                WHERE  session_id = :sid
                  AND  state NOT IN ('CLOSED','CANCELED','REJECTED')
            """),
            {"sid": session_id},
        )
    ).mappings().all()

    with localcontext() as ctx:
        ctx.prec = 60
        open_risk  = sum(Decimal(str(r["planned_risk_usd"])) for r in rows)
        gross_used = sum(Decimal(str(r["planned_entry_price"])) * r["planned_quantity"] for r in rows)
        sym_used   = sum(
            Decimal(str(r["planned_entry_price"])) * r["planned_quantity"]
            for r in rows if r["symbol"] == symbol
        )
    return open_risk, gross_used, sym_used


# ---------------------------------------------------------------------------
# Signal processing and order submission  (F3: correct FK insert order)
# ---------------------------------------------------------------------------

def _position_id(session_id: str, symbol: str) -> str:
    raw = json.dumps(["ORB", session_id, symbol], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


async def _persist_signal_rejection(
    session_id:   str,
    candidate:    dict,
    trigger_price: Decimal,
    trigger_time:  datetime,
    reason:        str,
) -> None:
    """Persist a rejected signal for observability."""
    sig_id = alt_orb.signal_id(
        trigger_time.date(), candidate["symbol"], trigger_time,
        candidate["or_high"], _resolved_feed,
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
                    id=sig_id, sid=session_id, symbol=candidate["symbol"],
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
    signal_id: "str | None",
    account_id: str,
    symbol: str,
    shadow_result: dict,
    baseline_quantity: int,
    shadow_quantity: "int | None",
    actual_quantity: int,
    candidate_snapshot_id: "str | None",
    candidate_content_digest: "str | None",
) -> None:
    """Persist decision attribution in a SEPARATE transaction.

    Failure here MUST NOT abort or interrupt the trading transaction.
    Uses its own DB session so a rollback cannot affect orb_positions/commands.
    """
    import uuid as _uuid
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
                    "intel_considered": (
                        [shadow_result.get("intelligence_id")]
                        if shadow_result.get("intelligence_id") else []
                    ),
                    "intel_applied": shadow_result.get("intelligence_ids_applied", []) or [],
                    "receipt_time": None,
                    "policy_id": shadow_result.get("policy_id", "BASELINE"),
                    "policy_version": shadow_result.get("policy_version", ""),
                    "baseline_qty": baseline_quantity,
                    "shadow_qty": shadow_quantity,
                    "actual_qty": actual_quantity,
                    "consumption_result": shadow_result.get("consumption_result", "FALLBACK"),
                    "reason_code": shadow_result.get("reason_code"),
                },
            )
            await _attr_db.commit()
    except Exception as _e:
        logger.warning(
            "attribution_persist_failed signal=%s symbol=%s error=%s",
            signal_id, symbol, _e,
        )
        # Attribution failure MUST NOT propagate — baseline execution continues


async def process_breakout_signal(
    session_id:    str,
    candidate:     dict,
    trigger_price: Decimal,
    trigger_time:  datetime,
    observed_at:   datetime,
    account:       dict,
    client:        httpx.AsyncClient,
    session_close: datetime,
    finalized_at:  datetime,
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
        pos_check = await client.get(f"{PAPER_BASE}/v2/positions/{sym}")
        if pos_check.status_code == 200:
            # Position exists — check if ORB owns it in this session
            async with _sessions() as db:
                orb_owns = await db.scalar(
                    text("SELECT count(*) FROM orb_positions WHERE session_id=:sid AND symbol=:sym AND state NOT IN ('CLOSED','CANCELED','REJECTED')"),
                    {"sid": session_id, "sym": sym}
                )
            if not orb_owns:
                logger.info("signal_rejected symbol=%s reason=UNRELATED_HOLDING_EXISTS — quarantining", sym)
                await _persist_signal_rejection(session_id, candidate, trigger_price, trigger_time, "UNRELATED_HOLDING_EXISTS")
                return
        elif pos_check.status_code == 404:
            pass  # No position for this symbol — allow entry
        else:
            # HTTP error (429, 500, etc.) — cannot verify ownership.
            # Fail safe: quarantine the symbol rather than risk selling shares
            # ORB did not buy. 429/500 do not raise exceptions so must be caught here.
            logger.warning("holding_check_http_error symbol=%s status=%d — quarantining (fail safe)",
                           sym, pos_check.status_code)
            await _persist_signal_rejection(session_id, candidate, trigger_price, trigger_time,
                                            "HOLDING_CHECK_UNAVAILABLE")
            return
    except Exception as exc:
        # Network-level failure — same fail-safe policy
        logger.warning("holding_check_failed symbol=%s err=%s — quarantining (fail safe)", sym, exc)
        await _persist_signal_rejection(session_id, candidate, trigger_price, trigger_time,
                                        "HOLDING_CHECK_UNAVAILABLE")
        return

    eligible, reason = alt_orb.is_entry_eligible(
        {"is_bullish": candidate["is_bullish"]}, observed_at, session_close, finalized_at,
    )
    if not eligible:
        logger.info("signal_rejected symbol=%s reason=%s", sym, reason)
        await _persist_signal_rejection(session_id, candidate, trigger_price, trigger_time, reason)
        return

    entry_limit = candidate.get("entry_limit")
    if not entry_limit:
        logger.info("signal_rejected symbol=%s reason=NO_ENTRY_LIMIT", sym)
        await _persist_signal_rejection(session_id, candidate, trigger_price, trigger_time, "NO_ENTRY_LIMIT")
        return

    if trigger_price > entry_limit:
        reason = "PRICE_EXCEEDS_LIMIT"
        logger.info("signal_rejected symbol=%s reason=%s trigger=%s limit=%s",
                    sym, reason, trigger_price, entry_limit)
        await _persist_signal_rejection(session_id, candidate, trigger_price, trigger_time, reason)
        return

    # Fetch a current executable quote — require ask <= entry_limit and age <= 10s
    try:
        qr = await client.get(
            f"{DATA_BASE}/v2/stocks/{sym}/quotes/latest",
            params={"feed": _resolved_feed},
        )
        qr.raise_for_status()
        qt  = qr.json().get("quote", {})
        ask = Decimal(str(qt.get("ap", 0) or 0))
        if ask <= 0 or ask > entry_limit:
            reason = "ASK_EXCEEDS_LIMIT"
            logger.info("signal_rejected symbol=%s reason=%s ask=%s limit=%s", sym, reason, ask, entry_limit)
            await _persist_signal_rejection(session_id, candidate, trigger_price, trigger_time, reason)
            return
        qt_ts = qt.get("t", "")
        if qt_ts:
            age = (datetime.now(UTC) - datetime.fromisoformat(qt_ts.replace("Z", "+00:00"))).total_seconds()
            if age > 10:
                reason = "STALE_QUOTE"
                logger.info("signal_rejected symbol=%s reason=%s age=%.1fs", sym, reason, age)
                await _persist_signal_rejection(session_id, candidate, trigger_price, trigger_time, reason)
                return
    except Exception as exc:
        logger.warning("quote_fetch_failed symbol=%s err=%s — skipping signal", sym, exc)
        await _persist_signal_rejection(session_id, candidate, trigger_price, trigger_time, "QUOTE_FETCH_FAILED")
        return

    position_id  = _position_id(session_id, sym)
    stop_ref     = candidate["stop_reference"]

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
            equity    = account["equity"]
            cash_free = account["cash"]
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
            logger.info("signal_rejected symbol=%s reason=ZERO_QUANTITY binding=%s",
                        sym, alloc.binding_constraint)
            await _persist_signal_rejection(
                session_id, candidate, trigger_price, trigger_time,
                f"ZERO_QUANTITY:{alloc.binding_constraint}",
            )
            return

        planned_risk = (entry_limit - stop_ref) * alloc.quantity  # based on baseline; updated below if active_paper

        # ── Shadow evaluation (non-blocking — reads module-level cache) ──────
        # Runs AFTER baseline allocation is determined, BEFORE any broker submission.
        # _intel_cache is populated by the background refresh task — no HTTP call here.
        # Wrapped in exception boundary: intelligence failures MUST NOT abort trading.
        _shadow_result: "dict | None" = None
        _shadow_qty: "int | None" = None
        try:
            if _intel_consumer and _intel_consumer.enabled:
                _cached_intel = _intel_cache
                _cached_snap  = _intel_cache_snap_id
                # Revalidate: cache must match the exact committed candidate snapshot
                if _cached_intel is None or _cached_snap != _cand_snap_id:
                    _cached_intel = None  # cache miss or stale — baseline fallback
                _shadow_result = _intel_consumer.shadow_evaluate(
                    baseline_decision={"allocations": {sym: alloc.quantity}},
                    candidate_snapshot_id=_cand_snap_id or "",
                    ranking_record=_cached_intel,
                    session_date=str(finalized_at.date() if finalized_at else ""),
                    config_digest=alt_orb.config()["digest"],
                    allocation_inputs={
                        sym: {
                            # Pass Decimal strings, not floats — precision required
                            "equity": str(equity),
                            "cash_free": str(cash_free),
                            "open_risk_usd": str(open_risk),
                            "symbol_used_usd": str(sym_used),
                            "gross_used_usd": str(gross_used),
                            "worst_entry_price": str(entry_limit),
                            "stop_price": str(stop_ref),
                            "or_volume": candidate["or_volume"],
                            "capital_ceiling": settings.ALTOGUARDA_PAPER_MAX_ALLOCATED_CAPITAL_USD,
                            "ranking_record": _cached_intel,
                        }
                    },
                )
                if _shadow_result:
                    _sd = _shadow_result.get("shadow_decision", {})
                    _allocs = _sd.get("allocations", {}) if isinstance(_sd, dict) else {}
                    if sym in _allocs:
                        _shadow_qty = _allocs[sym].get("shadow_qty")
                logger.info(
                    "shadow_eval sym=%s consumption=%s baseline_qty=%d shadow_qty=%s",
                    sym,
                    (_shadow_result or {}).get("consumption_result", "DISABLED"),
                    alloc.quantity,
                    _shadow_qty,
                )
        except Exception as _intel_exc:
            # Intelligence failure must not abort the baseline order
            logger.warning("shadow_eval_error sym=%s error=%s — baseline order unaffected", sym, _intel_exc)
            _shadow_result = None
            _shadow_qty = None

        # ── Determine actual order quantity ───────────────────────────────────
        # In active_paper mode: use intelligence-adjusted quantity if valid.
        # In disabled/shadow/fallback: always use baseline.
        # Constraint: adjusted_qty must be > 0 and <= baseline (never increases risk).
        _baseline_qty = alloc.quantity  # always preserved for attribution
        _actual_qty = _baseline_qty     # default: baseline
        _intel_applied_ids: list[str] = []

        if (
            _intel_consumer
            and _intel_consumer.active_paper
            and _shadow_qty is not None
            and isinstance(_shadow_qty, int)
            and 0 < _shadow_qty <= _baseline_qty  # never exceeds baseline risk
            and (_shadow_result or {}).get("consumption_result") == "ACTIVE_PAPER"
        ):
            _actual_qty = _shadow_qty
            _intel_applied_ids = (_shadow_result or {}).get("intelligence_ids_applied", [])
            logger.info(
                "active_paper_applied sym=%s baseline_qty=%d actual_qty=%d intel=%s",
                sym, _baseline_qty, _actual_qty,
                _intel_applied_ids[:1],
            )
        elif _intel_consumer and _intel_consumer.active_paper and _shadow_qty is None:
            logger.info(
                "active_paper_fallback sym=%s — no valid intelligence, baseline_qty=%d submitted",
                sym, _baseline_qty,
            )

        # Recalculate planned_risk using actual quantity (may differ from baseline in active_paper)
        planned_risk = (entry_limit - stop_ref) * _actual_qty

        # F3: insert in FK dependency order  ───────────────────────────────
        # 1. orb_signals  (no FK dependencies)
        sig_id = alt_orb.signal_id(
            trigger_time.date(), sym, trigger_time,
            candidate["or_high"], _resolved_feed,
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
                id=sig_id, sid=session_id, symbol=sym,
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
                id=position_id, sid=session_id, scope=settings.gate_scope,
                acct=settings.ALTOGUARDA_PAPER_ACCOUNT_ID,
                symbol=sym, asset_id=candidate["asset_id"],
                signal_id=sig_id,
                qty=_actual_qty, entry=str(entry_limit), stop=str(stop_ref),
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
                sid=session_id, scope=settings.gate_scope,
                acct=settings.ALTOGUARDA_PAPER_ACCOUNT_ID, symbol=sym,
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
                id=position_id, pid=position_id,
                payload=json.dumps({
                    "symbol": sym, "qty": _actual_qty,
                    "limit_price": str(entry_limit), "side": "buy",
                    "type": "limit", "time_in_force": "day",
                    "client_order_id": position_id,
                }),
            ),
        )
        # F3 end ────────────────────────────────────────────────────────────

    # ── Attribution persistence (after trading transaction commits) ────────────
    # Fires AFTER the advisory-lock context exits and the trading TX commits.
    # Uses a separate DB session — failure cannot affect already-committed trading records.
    asyncio.create_task(
        _persist_attribution_safe(
            session_id=session_id,
            signal_id=sig_id,
            account_id=str(account.get("account_id",
                           getattr(settings, "ALTOGUARDA_PAPER_ACCOUNT_ID", ""))),
            symbol=sym,
            shadow_result=_shadow_result or {
                "consumption_result": "DISABLED",
                "reason_code": "CONSUMER_DISABLED_OR_UNCONFIGURED",
                "intelligence_ids_applied": [],
            },
            baseline_quantity=_baseline_qty,
            shadow_quantity=_shadow_qty,
            actual_quantity=_actual_qty,  # = _baseline_qty in disabled/shadow; may differ in active_paper
            candidate_snapshot_id=_cand_snap_id,
            candidate_content_digest=_cand_digest,
        ),
        name=f"orb-attribution-{sig_id[:8]}",
    )

    # Mark symbol in-flight locally BEFORE broker POST
    _session_entries.add(sym)
    _active_positions[position_id] = {
        "symbol":               sym,
        "asset_id":             candidate["asset_id"],
        "state":                "SUBMITTED",
        "planned_quantity":     _actual_qty,
        "planned_entry_price":  float(entry_limit),
        "planned_stop_price":   float(stop_ref),
        "planned_risk_usd":     float(planned_risk),
        "atr14":                float(candidate["atr14"]),
        "broker_order_id":      None,
    }

    # POST limit order to Alpaca
    try:
        order_payload = {
            "symbol":           sym,
            "qty":              str(_actual_qty),
            "side":             "buy",
            "type":             "limit",
            "time_in_force":    "day",
            "limit_price":      str(entry_limit),
            "client_order_id":  position_id,
        }
        r = await client.post(f"{PAPER_BASE}/v2/orders", json=order_payload)
        r.raise_for_status()
        order_data     = r.json()
        broker_order_id = order_data.get("id", "")

        async with _sessions.begin() as db:
            await db.execute(
                text("""UPDATE orb_positions
                        SET state='SUBMITTED', broker_order_id=:oid, submitted_at=now()
                        WHERE id=:pid"""),
                {"oid": broker_order_id, "pid": position_id},
            )

        _active_positions[position_id]["broker_order_id"] = broker_order_id
        _active_positions[position_id]["state"]           = "SUBMITTED"
        logger.info("order_submitted symbol=%s qty=%d limit=%s broker_id=%s",
                    sym, alloc.quantity, entry_limit,
                    broker_order_id[:8] if broker_order_id else "?")

        asyncio.create_task(
            _cancel_if_unfilled(position_id, broker_order_id, sym, client),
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
            reconcile_position(position_id, client), name=f"lost-ack-recover-{sym}"
        )


async def _cancel_if_unfilled(
    position_id:     str,
    broker_order_id: str,
    sym:             str,
    client:          httpx.AsyncClient,
) -> None:
    """Cancel an unfilled entry order after 10 seconds.

    A 200/204 HTTP response to DELETE is a cancellation REQUEST, not confirmation.
    After requesting cancellation, poll the order state via REST GET until terminal.
    If a partial fill occurred before cancellation, protect the actual filled shares.
    """
    await asyncio.sleep(10)
    pos = _active_positions.get(position_id, {})
    if pos.get("state") not in ("SUBMITTED",):
        return

    # Request cancellation
    try:
        r = await client.delete(f"{PAPER_BASE}/v2/orders/{broker_order_id}")
        # 422 = already terminal; either way proceed to confirm state below
    except Exception as exc:
        logger.warning("cancel_request_failed symbol=%s err=%s", sym, exc)
        return

    # Wait for broker processing then confirm terminal state via REST GET
    await asyncio.sleep(1)
    for attempt in range(5):
        try:
            gr = await client.get(f"{PAPER_BASE}/v2/orders/{broker_order_id}")
            gr.raise_for_status()
            order        = gr.json()
            status       = order.get("status", "")
            filled_qty_i = int(float(order.get("filled_qty", 0) or 0))

            if status in ("filled", "partially_filled"):
                # Filled before cancel landed — handle as fill
                avg_str = order.get("filled_avg_price") or "0"
                if filled_qty_i > 0 and float(avg_str) > 0:
                    await handle_fill({
                        "order": {"id": broker_order_id},
                        "qty":   str(filled_qty_i),
                        "price": avg_str,
                    }, client)
                return

            if status in ("canceled", "expired", "rejected"):
                if filled_qty_i > 0:
                    # Partial fill occurred before cancel — protect actual shares
                    avg_str = order.get("filled_avg_price") or "0"
                    if float(avg_str) > 0:
                        await handle_fill({
                            "order": {"id": broker_order_id},
                            "qty":   str(filled_qty_i),
                            "price": avg_str,
                        }, client)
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
                    logger.info("entry_canceled_confirmed symbol=%s broker_id=%s",
                                sym, broker_order_id[:8])
                return

            # Still pending — back off and retry
            await asyncio.sleep(2 ** attempt)

        except Exception as exc:
            logger.warning("cancel_confirm_failed attempt=%d symbol=%s err=%s", attempt, sym, exc)
            await asyncio.sleep(2 ** attempt)

    logger.warning("cancel_unconfirmed symbol=%s — state left as SUBMITTED for REST reconciliation", sym)


# ---------------------------------------------------------------------------
# Unified position reconciliation — single source of truth for all order types
# ---------------------------------------------------------------------------

async def reconcile_position(position_id: str, client: httpx.AsyncClient) -> None:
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
        cmd_rows = (await db.execute(
            text("""SELECT id, command_type, payload, terminal_state
                    FROM orb_commands WHERE position_id=:pid ORDER BY submitted_at"""),
            {"pid": position_id},
        )).mappings().all()

        pos_row = (await db.execute(
            text("""SELECT symbol, state, actual_quantity, actual_avg_entry,
                           actual_stop_price, broker_order_id, stop_order_id, session_id,
                           planned_quantity, planned_entry_price, planned_stop_price, planned_risk_usd
                    FROM orb_positions WHERE id=:pid"""),
            {"pid": position_id},
        )).mappings().one_or_none()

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
        payload = cmd["payload"] if isinstance(cmd["payload"], dict) else json.loads(cmd["payload"] or "{}")
        client_oid = cmd["id"]  # command ID == client_order_id by construction

        try:
            r = await client.get(
                f"{PAPER_BASE}/v2/orders:by_client_order_id",
                params={"client_order_id": client_oid},
            )
            if r.status_code == 404:
                # Try direct broker ID lookup for ENTRY
                broker_oid = (payload.get("broker_order_id")
                              or (pos_row["broker_order_id"] if cmd["command_type"] == "ENTRY" else None)
                              or (pos_row["stop_order_id"] if cmd["command_type"] != "ENTRY" else None))
                if broker_oid:
                    r2 = await client.get(f"{PAPER_BASE}/v2/orders/{broker_oid}")
                    r = r2 if r2.status_code == 200 else r
            if r.status_code != 200:
                if cmd["command_type"] == "ENTRY":
                    all_entries_terminal = False
                continue
            order = r.json()
        except Exception as exc:
            logger.debug("reconcile_fetch_failed cmd=%s err=%s", client_oid[:8], exc)
            if cmd["command_type"] == "ENTRY":
                all_entries_terminal = False
            continue

        status = order.get("status", "")
        filled = int(float(order.get("filled_qty", 0) or 0))
        avg_p_str = order.get("filled_avg_price") or "0"
        avg_p = Decimal(str(avg_p_str)) if float(avg_p_str) > 0 else Decimal("0")
        is_terminal = status in ("filled", "canceled", "expired", "rejected")

        ctype = cmd["command_type"]
        if ctype == "ENTRY":
            cum_buy_qty += filled
            if avg_p > 0:
                cum_buy_cost += avg_p * filled
            if not is_terminal:
                all_entries_terminal = False
        elif ctype in ("STOP", "EXIT", "EMERGENCY_EXIT"):
            cum_sell_qty += filled
            if avg_p > 0:
                cum_sell_proceeds += avg_p * filled
            if not is_terminal and status in ("new", "partially_filled", "accepted", "pending_new"):
                has_active_stop = True
                active_stop_broker_id = order.get("id")

    remaining_shares = max(0, cum_buy_qty - cum_sell_qty)
    avg_entry = (cum_buy_cost / cum_buy_qty) if cum_buy_qty > 0 else Decimal("0")
    avg_exit = (cum_sell_proceeds / cum_sell_qty) if cum_sell_qty > 0 else Decimal("0")

    logger.debug(
        "reconcile pos=%s sym=%s remaining=%d buy=%d sell=%d all_entry_terminal=%s has_stop=%s",
        position_id[:8], sym, remaining_shares, cum_buy_qty, cum_sell_qty,
        all_entries_terminal, has_active_stop,
    )

    if remaining_shares == 0 and all_entries_terminal:
        pnl_gross = (avg_exit - avg_entry) * cum_buy_qty if avg_exit > 0 and avg_entry > 0 else Decimal("0")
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
        return

    if remaining_shares > 0 and all_entries_terminal and not has_active_stop:
        # Own shares but no active protection — compute and submit stop
        actual_stop_price: Decimal | None = None
        if atr > 0 and avg_entry > 0:
            actual_stop_price = alt_orb.stop_reference_price(avg_entry, atr)
        elif pos_row.get("actual_stop_price"):
            actual_stop_price = Decimal(str(pos_row["actual_stop_price"]))
        elif pos_row.get("planned_stop_price"):
            actual_stop_price = Decimal(str(pos_row["planned_stop_price"]))

        if not actual_stop_price or actual_stop_price <= 0:
            logger.error("cannot_protect symbol=%s no_valid_stop_price", sym)
            asyncio.create_task(_emergency_close(position_id, sym, remaining_shares, client))
            return

        stop_cmd_id = hashlib.sha256(f"stop:{position_id}:{remaining_shares}".encode()).hexdigest()[:32]
        try:
            r = await client.post(f"{PAPER_BASE}/v2/orders", json={
                "symbol": sym, "qty": str(remaining_shares), "side": "sell",
                "type": "stop", "time_in_force": "day",
                "stop_price": str(actual_stop_price),
                "client_order_id": stop_cmd_id,
            })
            if r.status_code not in (200, 201):
                # Verify by client_order_id — do not treat 422 as success without checking
                vr = await client.get(
                    f"{PAPER_BASE}/v2/orders:by_client_order_id",
                    params={"client_order_id": stop_cmd_id},
                )
                if vr.status_code == 200:
                    r = vr
                else:
                    logger.error("stop_submit_failed symbol=%s http=%d", sym, r.status_code)
                    asyncio.create_task(_emergency_close(position_id, sym, remaining_shares, client))
                    return

            stop_order = r.json()
            # Persist real broker order ID — never substitute client_order_id
            broker_stop_id = stop_order.get("id", "")

            async with _sessions.begin() as db:
                await db.execute(
                    text("""INSERT INTO orb_commands (id, position_id, command_type, payload, submitted_at)
                            VALUES (:id, :pid, 'STOP', :payload, now())
                            ON CONFLICT (id) DO UPDATE SET terminal_state=NULL"""),
                    dict(id=stop_cmd_id, pid=position_id,
                         payload=json.dumps({"symbol": sym, "qty": remaining_shares,
                                             "stop_price": str(actual_stop_price),
                                             "broker_order_id": broker_stop_id})),
                )
                await db.execute(
                    text("""UPDATE orb_positions
                            SET state='PROTECTED', stop_order_id=:soid,
                                actual_quantity=:qty, actual_avg_entry=:entry,
                                actual_stop_price=:stop,
                                protected_at=coalesce(protected_at, now())
                            WHERE id=:pid"""),
                    dict(soid=broker_stop_id, qty=cum_buy_qty, entry=str(avg_entry),
                         stop=str(actual_stop_price), pid=position_id),
                )
                await db.execute(
                    text("UPDATE orb_reservations SET state='CONSUMED' WHERE position_id=:pid AND state='PENDING'"),
                    {"pid": position_id},
                )
            _active_positions.get(position_id, {}).update({
                "state": "PROTECTED", "stop_order_id": broker_stop_id,
                "actual_quantity": cum_buy_qty,
            })
            logger.info("protection_placed symbol=%s qty=%d stop=%s broker_id=%s",
                        sym, remaining_shares, actual_stop_price, broker_stop_id[:8] if broker_stop_id else "?")

        except Exception as exc:
            logger.error("protection_failed symbol=%s err=%s", sym, exc)
            asyncio.create_task(_emergency_close(position_id, sym, remaining_shares, client))

    elif remaining_shares > 0 and has_active_stop:
        # Active stop exists. Check if its quantity matches remaining_shares.
        # Cancellation-race scenario: 40 shares filled → stop placed for 40 →
        # 60 more fill → now 100 owned but stop only covers 40.
        # Fetch the active stop's current qty from the broker to compare.
        async with _sessions.begin() as db:
            await db.execute(
                text("UPDATE orb_positions SET actual_quantity=:qty, actual_avg_entry=:entry WHERE id=:pid"),
                dict(qty=cum_buy_qty, entry=str(avg_entry), pid=position_id),
            )
        _active_positions.get(position_id, {})["actual_quantity"] = cum_buy_qty

        # Verify existing stop covers all remaining shares
        if active_stop_broker_id:
            try:
                sr = await client.get(f"{PAPER_BASE}/v2/orders/{active_stop_broker_id}")
                if sr.status_code == 200:
                    stop_data = sr.json()
                    stop_qty = int(float(stop_data.get("qty", 0) or 0))
                    stop_filled = int(float(stop_data.get("filled_qty", 0) or 0))
                    stop_remaining_qty = stop_qty - stop_filled
                    if stop_remaining_qty < remaining_shares:
                        # Stop doesn't cover all shares (cancellation race).
                        # 1. Request cancellation of old stop.
                        logger.info("stop_qty_mismatch symbol=%s stop_covers=%d owned=%d — reissuing",
                                    sym, stop_remaining_qty, remaining_shares)
                        await client.delete(f"{PAPER_BASE}/v2/orders/{active_stop_broker_id}")

                        # 2. Confirm cancellation is terminal before submitting replacement.
                        cancel_confirmed = False
                        for _ in range(5):
                            await asyncio.sleep(1)
                            cr = await client.get(f"{PAPER_BASE}/v2/orders/{active_stop_broker_id}")
                            if cr.status_code == 200:
                                cs = cr.json().get("status", "")
                                if cs in ("canceled", "expired", "rejected", "filled"):
                                    cancel_confirmed = True
                                    # Note: stop fills were already counted in cum_sell_qty
                                    # during the main command loop above. Do NOT add them
                                    # again here — that would double-count. remaining_shares
                                    # is already correct from cum_buy_qty - cum_sell_qty.
                                    break
                                # else: still pending — retry
                            elif cr.status_code == 404:
                                # Order no longer exists — treat as confirmed gone
                                cancel_confirmed = True
                                break
                            else:
                                # 429, 500, or other HTTP error — cannot confirm terminal
                                # state from this response. Retry; don't treat as confirmed.
                                logger.debug("stop_cancel_poll_error symbol=%s http=%d — retrying",
                                             sym, cr.status_code)
                                # intentionally no break — loop continues

                        if not cancel_confirmed:
                            logger.warning("stop_cancel_unconfirmed symbol=%s — skipping reissue", sym)
                            return  # bail out; reconcile_position will retry on next periodic tick

                        if remaining_shares <= 0:
                            return  # old stop filled the position — nothing left to protect

                        # 3. Determine stop price.
                        async with _sessions() as db:
                            sp_row = await db.scalar(
                                text("SELECT actual_stop_price FROM orb_positions WHERE id=:pid"),
                                {"pid": position_id}
                            )
                        actual_stop = Decimal(str(sp_row)) if sp_row else None
                        if not actual_stop and atr > 0 and avg_entry > 0:
                            actual_stop = alt_orb.stop_reference_price(avg_entry, atr)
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
                                    dict(id=new_stop_cid, pid=position_id,
                                         payload=json.dumps({"symbol": sym, "qty": remaining_shares,
                                                             "stop_price": str(actual_stop),
                                                             "client_order_id": new_stop_cid})),
                                )

                            # 5. Submit replacement.
                            r = await client.post(f"{PAPER_BASE}/v2/orders", json={
                                "symbol": sym, "qty": str(remaining_shares), "side": "sell",
                                "type": "stop", "time_in_force": "day",
                                "stop_price": str(actual_stop),
                                "client_order_id": new_stop_cid,
                            })
                            if r.status_code in (200, 201):
                                new_stop_bid = r.json().get("id", "")
                                async with _sessions.begin() as db:
                                    await db.execute(
                                        text("UPDATE orb_positions SET stop_order_id=:soid WHERE id=:pid"),
                                        {"soid": new_stop_bid, "pid": position_id},
                                    )
                                logger.info("stop_reissued symbol=%s qty=%d stop=%s broker_id=%s",
                                            sym, remaining_shares, actual_stop, new_stop_bid[:8] if new_stop_bid else "?")
            except Exception as exc:
                logger.warning("stop_coverage_check_failed symbol=%s err=%s", sym, exc)


# ---------------------------------------------------------------------------
# F4: Fill / terminal event handling
# ---------------------------------------------------------------------------

async def handle_fill(fill_event: dict, client: httpx.AsyncClient) -> None:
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
        if (pos.get("broker_order_id") == broker_order_id
                or pos.get("stop_order_id") == broker_order_id):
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
        except Exception:
            pass

    if not position_id:
        # Unknown order — reconcile all active positions to find it
        logger.debug("fill_unknown broker_id=%s — reconciling all active",
                     broker_order_id[:8] if broker_order_id else "?")
        for pid in list(_active_positions.keys()):
            if _active_positions.get(pid, {}).get("state") not in ("CLOSED", "CANCELED", "REJECTED"):
                asyncio.create_task(reconcile_position(pid, client), name=f"reconcile-{pid[:8]}")
        return

    asyncio.create_task(reconcile_position(position_id, client), name=f"reconcile-{position_id[:8]}")


async def _handle_order_terminal(broker_order_id: str, event: str, client: httpx.AsyncClient | None = None) -> None:
    """Route a terminal order event through reconcile_position().

    Does NOT make direct state transitions — a 'canceled' event may still have
    partial fills that require protection. reconcile_position() fetches the
    authoritative cumulative state from the broker before deciding action.
    """
    # Find the position this order belongs to
    position_id = None
    for pid, pos in list(_active_positions.items()):
        if pos.get("broker_order_id") == broker_order_id or pos.get("stop_order_id") == broker_order_id:
            position_id = pid
            break

    if not position_id:
        try:
            async with _sessions() as db:
                position_id = await db.scalar(
                    text("SELECT id FROM orb_positions WHERE broker_order_id=:oid OR stop_order_id=:oid LIMIT 1"),
                    {"oid": broker_order_id},
                )
        except Exception:
            pass

    if position_id and client:
        asyncio.create_task(reconcile_position(position_id, client), name=f"terminal-reconcile-{position_id[:8]}")
    else:
        logger.debug("order_terminal_unrouted broker_id=%s event=%s",
                     broker_order_id[:8] if broker_order_id else "?", event)


async def _emergency_close(
    position_id: str,
    sym:         str,
    qty:         int,
    client:      httpx.AsyncClient,
) -> None:
    """Emergency market close when stop submission fails.

    Persists a deterministic EXIT command BEFORE posting to broker.
    Uses client_order_id to recover ambiguous submissions without duplicates.
    Routes through reconcile_position() after submission to verify closure.
    """
    exit_cmd_id = hashlib.sha256(f"emergency:{position_id}:{qty}".encode()).hexdigest()[:32]

    for attempt in range(3):
        await asyncio.sleep(2 ** attempt)
        try:
            # Persist intent before every broker POST
            async with _sessions.begin() as db:
                await db.execute(
                    text("""INSERT INTO orb_commands (id, position_id, command_type, payload, submitted_at)
                         VALUES (:id, :pid, 'EMERGENCY_EXIT', :payload, now())
                         ON CONFLICT (id) DO NOTHING"""),
                    dict(id=exit_cmd_id, pid=position_id,
                         payload=json.dumps({"symbol": sym, "qty": qty, "type": "market",
                                             "client_order_id": exit_cmd_id})),
                )
                await db.execute(
                    text("UPDATE orb_positions SET state='RECOVERING' WHERE id=:pid AND state NOT IN ('EXITING','CLOSED')"),
                    {"pid": position_id},
                )
            r = await client.post(f"{PAPER_BASE}/v2/orders", json={
                "symbol": sym, "qty": str(qty), "side": "sell",
                "type": "market", "time_in_force": "day",
                "client_order_id": exit_cmd_id,
            })
            if r.status_code == 422:
                # Already submitted — verify via client_order_id
                vr = await client.get(f"{PAPER_BASE}/v2/orders:by_client_order_id",
                                      params={"client_order_id": exit_cmd_id})
                if vr.status_code != 200:
                    logger.error("emergency_close_422_unverified symbol=%s", sym)
                    continue
            else:
                r.raise_for_status()
            logger.warning("emergency_close_submitted symbol=%s attempt=%d", sym, attempt)
            # Route through reconcile to verify actual closure
            asyncio.create_task(reconcile_position(position_id, client), name=f"emergency-reconcile-{position_id[:8]}")
            return
        except Exception as exc:
            logger.error("emergency_close_failed symbol=%s attempt=%d err=%s", sym, attempt, exc)


# ---------------------------------------------------------------------------
# F4: Trade-update stream listener
# ---------------------------------------------------------------------------

async def _listen_trade_updates(client: httpx.AsyncClient) -> None:
    """Subscribe to Alpaca trade_updates and dispatch fills to handle_fill().
    F4: connects the existing handle_fill() to the running session.
    """
    try:
        from alpaca.trading.stream import TradingStream
    except ImportError:
        logger.warning("alpaca-py not installed — no trade-update stream; using REST polling")
        await _poll_orders_fallback(client)
        return

    ts = TradingStream(settings.ALPACA_KEY_ID, settings.ALPACA_SECRET_KEY, paper=True)

    async def _handler(data) -> None:
        try:
            event = getattr(data, "event", None)
            if event in ("fill", "partial_fill"):
                order  = data.order
                qty    = getattr(data, "qty",   None) or getattr(order, "filled_qty",      0)
                price  = getattr(data, "price", None) or getattr(order, "filled_avg_price", "0")
                await handle_fill({
                    "order": {"id": str(order.id)},
                    "qty":   str(qty),
                    "price": str(price),
                    "event": event,
                }, client)
            elif event in ("canceled", "expired", "rejected"):
                await _handle_order_terminal(str(data.order.id), event, client)
        except Exception as exc:
            logger.error("trade_update_handler_error event=%s err=%s",
                         getattr(data, "event", "?"), exc)

    ts.subscribe_trade_updates(_handler)
    logger.info("trade_updates_stream_starting")
    try:
        await ts._run_forever()
    except asyncio.CancelledError:
        logger.info("trade_updates_stream_stopped")


async def _poll_orders_fallback(client: httpx.AsyncClient) -> None:
    """REST polling fallback when alpaca-py is unavailable."""
    while True:
        try:
            r = await client.get(f"{PAPER_BASE}/v2/orders", params={"status": "all", "limit": 100})
            if r.status_code == 200:
                for order in r.json():
                    oid    = order.get("id", "")
                    status = order.get("status", "")
                    coid   = order.get("client_order_id", "")
                    # Find matching active position
                    for pid, pos in list(_active_positions.items()):
                        if pos.get("broker_order_id") == oid and pos.get("state") == "SUBMITTED":
                            if status in ("filled", "partially_filled"):
                                await handle_fill({
                                    "order": {"id": oid},
                                    "qty":   str(order.get("filled_qty", 0)),
                                    "price": str(order.get("filled_avg_price", "0")),
                                    "event": "fill" if status == "filled" else "partial_fill",
                                }, client)
                            elif status in ("canceled", "expired", "rejected"):
                                await _handle_order_terminal(oid, status, client)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.debug("order_poll_error err=%s", exc)
        await asyncio.sleep(5)


async def _periodic_reconciliation(client: httpx.AsyncClient) -> None:
    """REST reconciliation every 30 s for all active positions.

    Runs alongside the WebSocket trade-update stream throughout the session.
    Catches missed events, recovers from connection drops and verifies that
    DB PROTECTED states have corresponding active broker stops.
    """
    while True:
        try:
            await asyncio.sleep(30)
            active_pids = [
                pid for pid, pos in list(_active_positions.items())
                if pos.get("state") not in ("CLOSED", "CANCELED", "REJECTED")
            ]
            for pid in active_pids:
                try:
                    await reconcile_position(pid, client)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.debug("periodic_reconcile_error pid=%s err=%s", pid[:8], exc)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("periodic_reconciliation_loop_error err=%s", exc)


# ---------------------------------------------------------------------------
# EOD liquidation  (F5: uses actual session close from calendar)
# ---------------------------------------------------------------------------

async def eod_liquidation(session_id: str, client: httpx.AsyncClient) -> None:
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
        rows = (await db.execute(
            text("""SELECT id, symbol, state, actual_quantity, planned_quantity,
                           broker_order_id, stop_order_id
                    FROM orb_positions
                    WHERE session_id=:sid
                      AND state NOT IN ('CLOSED','CANCELED','REJECTED')"""),
            {"sid": session_id},
        )).mappings().all()

    for p in rows:
        sym          = p["symbol"]
        state        = p["state"]
        position_id  = p["id"]

        if state == "SUBMITTED":
            bid = p.get("broker_order_id")
            if bid:
                try:
                    r = await client.delete(f"{PAPER_BASE}/v2/orders/{bid}")
                    logger.info("eod_cancel_entry symbol=%s status=%d", sym, r.status_code)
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
                        r = await client.get(f"{PAPER_BASE}/v2/orders/{broker_id}")
                        order = r.json()
                        qty = int(float(order.get("filled_qty", 0) or 0))
                    except Exception:
                        pass
            if not qty or qty <= 0:
                # Last resort: query actual broker position (only ORB-owned symbols)
                try:
                    pr = await client.get(f"{PAPER_BASE}/v2/positions/{sym}")
                    if pr.status_code == 200:
                        qty = int(float(pr.json().get("qty", 0) or 0))
                except Exception:
                    pass
            if not qty or qty <= 0:
                logger.warning("eod_skip symbol=%s reason=UNKNOWN_ACTUAL_QUANTITY state=%s", sym, state)
                continue

            # Cancel existing stop — verify terminal before proceeding.
            # 300ms sleep is NOT sufficient confirmation. Poll until confirmed.
            stop_oid = p.get("stop_order_id")
            if stop_oid:
                try:
                    await client.delete(f"{PAPER_BASE}/v2/orders/{stop_oid}")
                    # Poll until stop is terminal (up to 5 attempts × 1s)
                    for _ in range(5):
                        await asyncio.sleep(1)
                        sr = await client.get(f"{PAPER_BASE}/v2/orders/{stop_oid}")
                        if sr.status_code == 200:
                            st = sr.json().get("status", "")
                            if st in ("canceled", "expired", "rejected", "filled"):
                                # Stop filled before cancel landed — reconcile
                                if st == "filled":
                                    asyncio.create_task(reconcile_position(position_id, client))
                                    qty = 0  # stop fill closed the position
                                break
                except Exception as exc:
                    logger.warning("eod_stop_cancel_failed symbol=%s err=%s", sym, exc)

            if not qty or qty <= 0:
                # Stop filled the position — skip market exit
                continue

            # Submit market exit (idempotent via client_order_id)
            exit_id = hashlib.sha256(f"exit:{position_id}".encode()).hexdigest()[:32]
            try:
                async with _sessions.begin() as db:
                    await db.execute(
                        text("""INSERT INTO orb_commands
                                    (id, position_id, command_type, payload, submitted_at)
                                VALUES (:id, :pid, 'EXIT', :payload, now())
                                ON CONFLICT (id) DO NOTHING"""),
                        dict(id=exit_id, pid=position_id,
                             payload=json.dumps({"symbol": sym, "qty": qty, "type": "market"})),
                    )
                    await db.execute(
                        text("UPDATE orb_positions SET state='EXITING' WHERE id=:pid AND state NOT IN ('EXITING','CLOSED')"),
                        {"pid": position_id},
                    )
                r = await client.post(f"{PAPER_BASE}/v2/orders", json={
                    "symbol": sym, "qty": str(qty), "side": "sell",
                    "type": "market", "time_in_force": "day",
                    "client_order_id": exit_id,
                })
                if r.status_code == 422:
                    logger.info("eod_exit_already_submitted symbol=%s", sym)
                else:
                    r.raise_for_status()
                if position_id in _active_positions:
                    _active_positions[position_id]["state"] = "EXITING"
                logger.info("eod_exit_submitted symbol=%s qty=%d", sym, qty)
            except Exception as exc:
                logger.error("eod_exit_failed symbol=%s err=%s", sym, exc)

    logger.info("eod_liquidation_complete session_id=%s", session_id[:16])


# ---------------------------------------------------------------------------
# Broker reconciliation (called on restart to sync DB with live broker state)
# ---------------------------------------------------------------------------

async def _reconcile_broker_state(client: httpx.AsyncClient, session_id: str) -> None:
    """On container restart, reconcile each active position against the broker.

    For every orb_position not yet closed/canceled/rejected, fetch the entry order
    from Alpaca.  If it filled (fully or partially), trigger handle_fill() to ensure
    the stop-market is submitted.  This guarantees protection is not lost across restarts.
    """
    async with _sessions() as db:
        rows = (await db.execute(
            text("""SELECT id, symbol, broker_order_id, stop_order_id, state
                    FROM orb_positions
                    WHERE session_id=:sid
                      AND state NOT IN ('CLOSED','CANCELED','REJECTED')"""),
            {"sid": session_id},
        )).mappings().all()

    for p in rows:
        bid = p.get("broker_order_id")
        if not bid:
            continue
        try:
            r = await client.get(f"{PAPER_BASE}/v2/orders/{bid}")
            if r.status_code == 404:
                continue
            r.raise_for_status()
            order      = r.json()
            status     = order.get("status", "")
            filled_qty = int(float(order.get("filled_qty", 0) or 0))
            avg_price  = order.get("filled_avg_price") or "0"

            if status in ("filled", "partially_filled") and filled_qty > 0 and float(avg_price) > 0:
                await handle_fill({
                    "order": {"id": bid},
                    "qty":   str(filled_qty),
                    "price": avg_price,
                }, client)
            elif status in ("canceled", "expired", "rejected"):
                await _handle_order_terminal(bid, status, client)
        except Exception as exc:
            logger.warning("reconcile_failed symbol=%s err=%s", p["symbol"], exc)


# ---------------------------------------------------------------------------
# Session orchestrator  (all fixes applied)
# ---------------------------------------------------------------------------

async def _wait_until(target: datetime) -> None:
    now = datetime.now(UTC)
    if target > now:
        await asyncio.sleep((target - now).total_seconds())


def _today_et() -> date:
    return datetime.now(ET).date()


def _et(d: date, t: time) -> datetime:
    return datetime.combine(d, t, tzinfo=ET).astimezone(UTC)


async def _intel_refresh_loop(snap_id: str, session_dt: str) -> None:
    """Background intelligence cache refresh. Never raises into caller — non-blocking."""
    global _intel_cache, _intel_cache_snap_id
    consumer = _intel_consumer
    if consumer is None or not consumer.enabled:
        return
    interval = int(getattr(settings, "ALT_AGI_CACHE_MAX_SECONDS", 300) or 300)
    try:
        while True:
            try:
                record = await consumer.fetch_candidate_ranking(
                    snap_id,
                    strategy_id="ALT-ORB-01",
                    session_date=session_dt,
                )
                if record is not None:
                    _intel_cache = record
                    _intel_cache_snap_id = snap_id
                    logger.info("intel_cache_refreshed snap=%s intel=%s",
                                snap_id[:12], record.get("intelligence_id", "?")[:12])
                else:
                    logger.debug("intel_cache: no applicable intelligence for %s", snap_id[:12])
            except Exception as exc:
                logger.debug("intel_cache_refresh_error (non-fatal): %s", exc)
            await asyncio.sleep(interval)
    except asyncio.CancelledError:
        logger.debug("intel_refresh_loop cancelled")


async def run_session(session_date: date) -> None:  # noqa: C901 (complexity OK for orchestrator)
    """Run one full trading session for ALT-ORB-01."""
    global _session_entries, _active_positions, _or_data, _candidates
    global _session_id, _new_entries_open, _resolved_feed
    global _intel_consumer, _intel_cache, _intel_cache_snap_id, _intel_refresh_task
    global _cand_snap_id, _cand_digest

    if not _authorized():
        logger.error("ORB_SESSION_NOT_AUTHORIZED")
        return

    # F6: resolve feed once per session
    _resolved_feed = _resolve_feed()

    # Reset per-session state
    _session_entries  = set()
    _active_positions = {}
    _or_data          = {}
    _candidates       = []
    _session_id       = None
    _new_entries_open = True
    # Reset intelligence consumer state
    _intel_consumer     = build_consumer_from_settings()
    _intel_cache        = None
    _intel_cache_snap_id = None
    _intel_refresh_task = None
    _cand_snap_id       = None
    _cand_digest        = None

    logger.info("orb_session_start date=%s feed=%s intel_mode=%s",
                session_date, _resolved_feed,
                _intel_consumer._mode if _intel_consumer else "disabled")

    async with _alpaca_client() as client:
        # F5: use exchange calendar — skip if market closed (holiday/weekend)
        schedule = await _get_session_schedule(session_date, client)
        if schedule is None:
            logger.info("market_closed date=%s — skipping session", session_date)
            return
        market_open, session_close = schedule

        # Verify account identity
        account = await _get_account(client)
        expected = settings.ALTOGUARDA_PAPER_ACCOUNT_ID
        if account.get("id") != expected and account.get("account_number") != expected:
            logger.error("ACCOUNT_IDENTITY_MISMATCH expected=%s got=%s",
                         expected[:8], str(account.get("id", ""))[:8])
            return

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
            logger.info("session_restored session_id=%s — skipping OR collection", existing_sid[:16])
            _session_id = existing_sid
            # Restore candidates from DB
            async with _sessions() as db:
                rows = (await db.execute(
                    text("""SELECT symbol, asset_id, or_open, or_high, or_low, or_close,
                                   or_volume, rvol, rvol_rank, is_bullish, atr14,
                                   entry_limit, stop_reference
                            FROM   orb_opening_ranges
                            WHERE  session_id=:sid
                            ORDER  BY rvol_rank"""),
                    {"sid": existing_sid},
                )).mappings().all()
                for r in rows:
                    _candidates.append({
                        k: (Decimal(str(v)) if k in
                            ("or_open","or_high","or_low","or_close","rvol","atr14",
                             "entry_limit","stop_reference") and v is not None
                            else v)
                        for k, v in r.items()
                    })
                # Restore session entries
                pos_rows = (await db.execute(
                    text("""SELECT symbol, broker_order_id, state, planned_quantity,
                                   planned_entry_price, planned_stop_price,
                                   planned_risk_usd, actual_quantity, stop_order_id, id
                            FROM   orb_positions
                            WHERE  session_id=:sid"""),
                    {"sid": existing_sid},
                )).mappings().all()
                for p in pos_rows:
                    if p["state"] not in ("CANDIDATE",):
                        _session_entries.add(p["symbol"])
                    if p["state"] not in ("CLOSED","CANCELED","REJECTED"):
                        _active_positions[p["id"]] = {
                            "symbol":               p["symbol"],
                            "broker_order_id":      p["broker_order_id"],
                            "state":                p["state"],
                            "planned_quantity":     p["planned_quantity"],
                            "planned_entry_price":  float(p["planned_entry_price"] or 0),
                            "planned_stop_price":   float(p["planned_stop_price"] or 0),
                            "planned_risk_usd":     float(p["planned_risk_usd"] or 0),
                            "actual_quantity":      p["actual_quantity"],
                            "stop_order_id":        p["stop_order_id"],
                            "atr14":                0.0,  # fetched on demand
                        }
            logger.info("session_restored candidates=%d active_positions=%d session_entries=%d",
                        len(_candidates), len(_active_positions), len(_session_entries))

            # F6-restart: define _on_breakout at session scope (available in both branches)
            finalized_at = datetime.now(UTC)

            async def _on_breakout(event) -> None:  # type: ignore[misc]
                if not _new_entries_open or finalized_at is None:
                    return
                cand = next((c for c in _candidates if c["symbol"] == event.symbol), None)
                if not cand:
                    return
                account_now = await _get_account(client)
                await process_breakout_signal(
                    _session_id, cand,
                    trigger_price=event.trigger_price,
                    trigger_time=event.trigger_time,
                    observed_at=event.observed_at,
                    account=account_now,
                    client=client,
                    session_close=session_close,
                    finalized_at=finalized_at,
                )

            # Recreate IEX stream from persisted candidate list
            stream = None
            stream_task = None
            restored_symbols = [c["symbol"] for c in _candidates if c.get("symbol")][:30]
            if restored_symbols:
                try:
                    from app.brokers.orb_stream import ORBStream, OROpeningRange as _OR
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
                                or_open=c["or_open"], or_high=c["or_high"],
                                or_low=c["or_low"],   or_close=c["or_close"],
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
            await _reconcile_broker_state(client, existing_sid)
        else:
            # PRE-MARKET: build universe, fetch OR baseline
            universe = await build_universe(session_date, client, feed=_resolved_feed)
            if not universe:
                logger.warning("EMPTY_UNIVERSE session=%s", session_date)
                return

            symbols = [u["symbol"] for u in universe]
            baseline = await fetch_or_baseline(symbols, session_date, client, feed=_resolved_feed)
            symbols_with_baseline = [s for s in symbols if s in baseline]
            logger.info("universe=%d symbols_with_baseline=%d", len(symbols), len(symbols_with_baseline))

            # Persist session to DB
            async with _sessions.begin() as db:
                _session_id = await persist_session(db, session_date, universe, _resolved_feed)

            # Determine OR window times
            or_start          = _et(session_date, time(9, 30))
            finalize_target   = _et(session_date, time(9, 35, 30))

            # Connect IEX stream
            stream = None
            try:
                from app.brokers.orb_stream import ORBStream, BreakoutEvent
            except ImportError:
                logger.warning("orb_stream unavailable — using REST polling for OR")
                ORBStream = None

            finalized_at: datetime | None = None

            async def _on_breakout(event) -> None:
                if not _new_entries_open or finalized_at is None:
                    return
                cand = next((c for c in _candidates if c["symbol"] == event.symbol), None)
                if not cand:
                    return
                account_now = await _get_account(client)
                await process_breakout_signal(
                    _session_id, cand,
                    trigger_price=event.trigger_price,
                    trigger_time=event.trigger_time,
                    observed_at=event.observed_at,
                    account=account_now,
                    client=client,
                    session_close=session_close,
                    finalized_at=finalized_at,
                )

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
                                sym, session_date,
                                settings.ALPACA_KEY_ID, settings.ALPACA_SECRET_KEY,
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
                            "or_open":    snap.or_open,
                            "or_high":    snap.or_high,
                            "or_low":     snap.or_low,
                            "or_close":   snap.or_close,
                            "or_volume":  snap.or_volume,
                            "is_bullish": snap.is_bullish,
                        }
            else:
                # REST-only fallback
                from app.brokers.orb_stream import fetch_rest_opening_range
                for sym in symbols_with_baseline:
                    try:
                        snap = await fetch_rest_opening_range(
                            sym, session_date,
                            settings.ALPACA_KEY_ID, settings.ALPACA_SECRET_KEY,
                            feed=_resolved_feed,
                        )
                        if snap:
                            _or_data[sym] = {
                                "or_open":    snap.or_open,
                                "or_high":    snap.or_high,
                                "or_low":     snap.or_low,
                                "or_close":   snap.or_close,
                                "or_volume":  snap.or_volume,
                                "is_bullish": snap.is_bullish,
                            }
                    except Exception as exc:
                        logger.debug("rest_or_failed sym=%s err=%s", sym, exc)
            # ── F1 end ──────────────────────────────────────────────────────

            # Step 3: compute and persist candidates  (F2: no db.commit inside)
            async with _sessions.begin() as db:
                _candidates = await finalize_candidates(
                    db, _session_id, _or_data, baseline, universe,
                )
            finalized_at = datetime.now(UTC)
            # (do NOT call stream.finalize_opening_range again — already done above)

            logger.info("candidates_finalized count=%d", len(_candidates))

            # Build canonical candidate snapshot identity from committed DB data
            if _candidates and _session_id:
                _frozen_at_row = await db.execute(
                    text("SELECT frozen_at FROM orb_sessions WHERE id=:sid"),
                    {"sid": _session_id},
                )
                _frozen_at_committed = (_frozen_at_row.fetchone() or [None])[0]
                if _frozen_at_committed is None:
                    # Cannot compute canonical identity without committed frozen_at.
                    # Intelligence refresh will not start — baseline strategy operates normally.
                    logger.warning("canonical_snap_id: orb_sessions.frozen_at is null — intel disabled")
                    _cand_snap_id = None
                    _cand_digest = None
                else:
                    _cand_snap_id = candidate_snap_id(
                        _session_id, _frozen_at_committed, alt_orb.config()["digest"]
                    )
                    _cand_digest = candidate_content_digest(
                        _candidates, _session_id, alt_orb.config()["digest"]
                    )
                    logger.info("canonical_snap_id=%s digest=%s", _cand_snap_id[:12], _cand_digest[:12])

            # Start background intelligence refresh if enabled (non-blocking)
            if _intel_consumer and _intel_consumer.enabled and _candidates and _session_id and _cand_snap_id:
                if _intel_refresh_task:
                    _intel_refresh_task.cancel()
                _intel_refresh_task = asyncio.create_task(
                    _intel_refresh_loop(_cand_snap_id, str(session_date)),
                    name="orb-intel-refresh",
                )
                logger.info("intel_refresh_started snap_id=%s", _cand_snap_id[:12])

        # Start trade-update listener and periodic REST reconciliation alongside stream
        trade_task = asyncio.create_task(
            _listen_trade_updates(client), name="orb-trade-updates",
        )
        recon_task = asyncio.create_task(
            _periodic_reconciliation(client), name="orb-periodic-recon",
        )

        entry_cutoff  = session_close - timedelta(minutes=30)
        eod_liq_start = session_close - timedelta(minutes=15)

        # Monitor until entry cutoff
        await _wait_until(entry_cutoff)
        _new_entries_open = False
        logger.info("entry_window_closed — no new entries")

        # EOD liquidation
        await _wait_until(eod_liq_start)
        await eod_liquidation(_session_id, client)

        # Wait for session close + 5 min reconciliation
        await _wait_until(session_close + timedelta(minutes=5))

        # Final reconcile
        try:
            r = await client.get(f"{PAPER_BASE}/v2/positions")
            r.raise_for_status()
            strategy_syms = {
                pos["symbol"] for pos in _active_positions.values()
                if pos.get("state") not in ("CLOSED", "CANCELED", "REJECTED")
            }
            for p in r.json():
                if p.get("symbol") in strategy_syms:
                    logger.error("RESIDUAL_POSITION_AFTER_CLOSE symbol=%s qty=%s",
                                 p["symbol"], p.get("qty"))
        except Exception as exc:
            logger.warning("post_session_reconcile_error err=%s", exc)

        # Cancel background tasks
        for t in (trade_task, recon_task):
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
        if "stream_task" in dir() and not stream_task.done():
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

    logger.info("orb_session_complete date=%s", session_date)


# ---------------------------------------------------------------------------
# Main entrypoint  (F5: calendar-driven scheduling)
# ---------------------------------------------------------------------------

async def main() -> None:
    """Main loop — runs every trading day, driven by Alpaca exchange calendar."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    if not _authorized():
        logger.error("ORB_NOT_AUTHORIZED — check ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED")
        return

    logger.info("orb_worker_start version=%s.%s feed_config=%s",
                alt_orb.ID, alt_orb.VERSION,
                settings.ALTOGUARDA_PAPER_MARKET_DATA_FEED)

    async with _alpaca_client() as probe:
        while True:
            now_et = datetime.now(ET)
            today  = now_et.date()

            # F5: use Alpaca calendar instead of hardcoded weekday check
            try:
                schedule = await _get_session_schedule(today, probe)
            except Exception as exc:
                logger.warning("calendar_fetch_error err=%s — retrying in 60s", exc)
                await asyncio.sleep(60)
                continue

            if schedule is None:
                # Market closed today; wait until next open
                try:
                    next_open = await _next_market_open(probe)
                except Exception:
                    next_open = _et(today + timedelta(days=1), time(8, 0))
                wait_secs = max((next_open - datetime.now(UTC)).total_seconds() - 3600, 60)
                logger.info("market_closed date=%s — sleeping %.0fs until pre-market", today, wait_secs)
                await asyncio.sleep(wait_secs)
                continue

            market_open, market_close = schedule

            # If past close (+ 10 min buffer), skip to next day
            if datetime.now(UTC) >= market_close + timedelta(minutes=10):
                try:
                    next_open = await _next_market_open(probe)
                except Exception:
                    next_open = _et(today + timedelta(days=1), time(8, 0))
                wait_secs = max((next_open - datetime.now(UTC)).total_seconds() - 3600, 60)
                logger.info("session_complete — sleeping %.0fs until next pre-market", wait_secs)
                await asyncio.sleep(wait_secs)
                continue

            # If before pre-market prep time (market_open - 90 min), wait
            prep_time = market_open - timedelta(minutes=90)
            if datetime.now(UTC) < prep_time:
                wait_secs = (prep_time - datetime.now(UTC)).total_seconds()
                logger.info("pre_market_wait %.0fs", wait_secs)
                await asyncio.sleep(max(wait_secs, 1))
                continue

            try:
                await run_session(today)
            except Exception:
                logger.exception("session_error date=%s", today)

            # After session complete, sleep until next day's pre-market
            try:
                next_open = await _next_market_open(probe)
                wait_secs = max((next_open - datetime.now(UTC)).total_seconds() - 3600, 60)
            except Exception:
                wait_secs = 3600
            await asyncio.sleep(wait_secs)


if __name__ == "__main__":
    asyncio.run(main())
