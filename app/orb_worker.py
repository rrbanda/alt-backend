"""ALT-ORB-01 autonomous intraday opening range breakout executor.

Authorization: ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED=true in environment.
No standing grant, no AAPL proof, no pilot consent required.
Manages its own orb_positions / orb_commands tables; never touches
momentum_run_positions or momentum_writes.

Lifecycle per session:
  PRE-MARKET → OR COLLECTION (09:30–09:35) → FINALIZE+FREEZE
  → ENTRY WINDOW (continuous) → ENTRY CUTOFF (close-30m)
  → EOD LIQUIDATION (close-15m) → POST-CLOSE RECONCILE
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

ET = ZoneInfo("America/New_York")
logger = logging.getLogger(__name__)

PAPER_BASE = "https://paper-api.alpaca.markets"
DATA_BASE = "https://data.alpaca.markets"

# Per-session mutable state (reset each day)
_session_entries: set[str] = set()       # symbols with an accepted entry
_active_positions: dict[str, dict] = {}  # position_id → position dict
_or_data: dict[str, dict] = {}           # symbol → finalized OR snapshot
_candidates: list[dict] = []             # top-20 frozen list
_session_id: str | None = None
_new_entries_open: bool = True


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
# HTTP client helpers
# ---------------------------------------------------------------------------

def _alpaca_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        headers={
            "APCA-API-KEY-ID": settings.ALPACA_KEY_ID,
            "APCA-API-SECRET-KEY": settings.ALPACA_SECRET_KEY,
        },
        timeout=httpx.Timeout(connect=5.0, read=15.0, write=5.0, pool=5.0),
    )


async def _get_account(client: httpx.AsyncClient) -> dict:
    """Fetch account from Alpaca; return equity, cash, buying_power."""
    r = await client.get(f"{PAPER_BASE}/v2/account")
    r.raise_for_status()
    data = r.json()
    return {
        "equity": Decimal(str(data["equity"])),
        "cash": Decimal(str(data["cash"])),
        "buying_power": Decimal(str(data["buying_power"])),
        "account_number": data.get("account_number", ""),
        "id": data.get("id", ""),
    }


async def _get_bars(
    client: httpx.AsyncClient,
    symbols: list[str],
    start: str,
    end: str,
    timeframe: str = "1Day",
    feed: str = "iex",
    limit: int = 50,
) -> dict[str, list[dict]]:
    """Fetch historical bars from Alpaca data API. Returns {symbol: [bars]}."""
    params: dict[str, Any] = {
        "symbols": ",".join(symbols),
        "timeframe": timeframe,
        "start": start,
        "end": end,
        "feed": feed,
        "limit": limit,
        "sort": "asc",
    }
    result: dict[str, list[dict]] = {s: [] for s in symbols}
    next_token: str | None = None
    while True:
        if next_token:
            params["page_token"] = next_token
        r = await client.get(f"{DATA_BASE}/v2/stocks/bars", params=params)
        r.raise_for_status()
        body = r.json()
        bars_map = body.get("bars", {})
        for sym, bars in bars_map.items():
            result.setdefault(sym, []).extend(bars)
        next_token = body.get("next_page_token")
        if not next_token:
            break
    return result


# ---------------------------------------------------------------------------
# Universe construction
# ---------------------------------------------------------------------------

async def build_universe(session_date: date, client: httpx.AsyncClient) -> list[dict]:
    """Build premarket universe: top-30 US common stocks by ADV, filtered by ATR and price.

    Uses IEX historical daily bars (consistent with IEX real-time feed for paper).
    Filters: prior_close > $5, adv_shares >= 1_000_000, atr14 > $0.50.
    Returns top-30 by ADV (IEX WebSocket limit), ranked by ADV descending.
    """
    # Fetch asset list (all active US equities)
    r = await client.get(
        f"{PAPER_BASE}/v2/assets",
        params={"status": "active", "asset_class": "us_equity"},
    )
    r.raise_for_status()
    assets = r.json()

    # Filter to common stocks that are tradable, fractionable or whole-share
    common = [
        a for a in assets
        if a.get("tradable") and a.get("exchange") not in ("OTC",)
        and a.get("status") == "active"
    ]

    # Fetch last 30 daily bars for ATR(14) and ADV calculation
    # Process in batches of 50 symbols to stay within rate limits
    bar_data: dict[str, list[dict]] = {}
    syms = [a["symbol"] for a in common]
    end_dt = session_date.isoformat()
    # Request extra days to account for non-trading days
    start_dt = (session_date - timedelta(days=45)).isoformat()

    batch_size = 50
    for i in range(0, min(len(syms), 500), batch_size):
        batch = syms[i : i + batch_size]
        try:
            bars = await _get_bars(
                client, batch, start_dt, end_dt, timeframe="1Day", feed="iex", limit=30
            )
            bar_data.update(bars)
        except Exception as exc:
            logger.warning("universe_bar_fetch_error batch_start=%d err=%s", i, exc)
        await asyncio.sleep(0.1)  # respect rate limits

    asset_by_symbol = {a["symbol"]: a for a in common}
    universe = []
    for sym, bars in bar_data.items():
        if len(bars) < 15:
            continue
        try:
            # Build bar objects for ATR
            class _Bar:
                __slots__ = ("high", "low", "close", "volume")
                def __init__(self, b):
                    self.high = Decimal(str(b["h"]))
                    self.low = Decimal(str(b["l"]))
                    self.close = Decimal(str(b["c"]))
                    self.volume = int(b["v"])

            bar_objs = [_Bar(b) for b in bars]
            prior_close = bar_objs[-1].close
            atr_val = alt_orb.atr14(bar_objs)
            adv_shares = Decimal(sum(b.volume for b in bar_objs[-20:]) / min(20, len(bar_objs)))
            adv_dollar = sum(bar_objs[-20:], bar_objs[0].close * adv_shares) if False else \
                Decimal(str(sum(b.close * b.volume for b in bar_objs[-20:]) / min(20, len(bar_objs))))

            if prior_close <= Decimal("5") or adv_shares < Decimal("1000000") or atr_val <= Decimal("0.50"):
                continue

            a = asset_by_symbol.get(sym)
            if not a:
                continue

            universe.append({
                "symbol": sym,
                "asset_id": a["id"],
                "atr14": atr_val,
                "adv20": adv_dollar,
                "adv_shares": adv_shares,
                "prior_close": prior_close,
            })
        except Exception as exc:
            logger.debug("universe_filter_skip symbol=%s err=%s", sym, exc)

    # Sort by ADV descending; cap at 30 for IEX
    universe.sort(key=lambda x: x["adv20"], reverse=True)
    universe = universe[:30]
    for i, item in enumerate(universe):
        item["rank"] = i + 1

    logger.info("universe_built session=%s eligible=%d selected=%d", session_date, len(universe), len(universe))
    return universe


# ---------------------------------------------------------------------------
# Opening range baseline (14 prior sessions)
# ---------------------------------------------------------------------------

async def fetch_or_baseline(
    symbols: list[str],
    session_date: date,
    client: httpx.AsyncClient,
    feed: str = "iex",
) -> dict[str, list[int]]:
    """Fetch 14 prior sessions of 09:30-09:35 opening volume per symbol.

    Returns {symbol: [vol_session_1, ..., vol_session_14]} for symbols
    with enough history. Symbols with < 14 valid sessions are omitted.
    Uses same feed as the real-time opening range collection (IEX for paper).
    """
    # Request 5-min bars from prior 20 trading sessions to cover weekends/holidays
    end_dt = session_date.isoformat()
    start_dt = (session_date - timedelta(days=35)).isoformat()

    result: dict[str, list[int]] = {}
    batch_size = 10  # smaller batches for 1-min data

    for i in range(0, len(symbols), batch_size):
        batch = symbols[i : i + batch_size]
        try:
            # Fetch 1-min bars for the opening window across prior sessions
            bars = await _get_bars(
                client, batch,
                f"{start_dt}T09:30:00-05:00",
                f"{end_dt}T09:35:00-05:00",
                timeframe="1Min",
                feed=feed,
                limit=500,
            )
            for sym, sym_bars in bars.items():
                # Group bars by date, sum volume for 09:30-09:34 bars only
                by_date: dict[date, int] = {}
                for b in sym_bars:
                    ts = datetime.fromisoformat(b["t"]).astimezone(ET)
                    if ts.time() >= time(9, 30) and ts.time() < time(9, 35):
                        d = ts.date()
                        by_date[d] = by_date.get(d, 0) + int(b["v"])
                # Exclude today, sort by date, take last 14
                dates = sorted(d for d in by_date if d < session_date)
                if len(dates) >= 14:
                    result[sym] = [by_date[d] for d in dates[-14:]]
        except Exception as exc:
            logger.warning("or_baseline_fetch_error batch=%s err=%s", batch, exc)
        await asyncio.sleep(0.2)

    logger.info("or_baseline_fetched session=%s symbols_with_baseline=%d", session_date, len(result))
    return result


# ---------------------------------------------------------------------------
# DB persistence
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
    """Write orb_sessions and orb_universe rows; return session_id."""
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
        await db.execute(
            text("""
                INSERT INTO orb_universe
                    (session_id, symbol, asset_id, atr14, adv20, prior_close, rank)
                VALUES (:sid, :symbol, :asset_id, :atr14, :adv20, :prior_close, :rank)
                ON CONFLICT (session_id, symbol) DO NOTHING
            """),
            dict(
                sid=sid,
                symbol=item["symbol"],
                asset_id=item["asset_id"],
                atr14=str(item["atr14"]),
                adv20=str(item["adv20"]),
                prior_close=str(item["prior_close"]),
                rank=item["rank"],
            ),
        )
    await db.commit()
    logger.info("session_persisted id=%s session=%s", sid[:16], session_date)
    return sid


async def finalize_candidates(
    db,
    session_id: str,
    or_snapshots: dict[str, dict],
    baseline: dict[str, list[int]],
    universe: list[dict],
) -> list[dict]:
    """Compute RVOL, freeze top-20, persist orb_opening_ranges. Returns top-20 list."""
    universe_by_sym = {u["symbol"]: u for u in universe}
    candidates_raw = []

    for sym, snap in or_snapshots.items():
        if sym not in baseline or sym not in universe_by_sym:
            continue
        base_vols = baseline[sym]
        rv = alt_orb.rvol(snap["or_volume"], base_vols)
        if rv is None or rv < Decimal("1.0"):
            continue
        u = universe_by_sym[sym]
        atr = u["atr14"]
        or_high = snap["or_high"]
        entry_lim = alt_orb.entry_limit_price(or_high, atr)
        stop_ref = alt_orb.stop_reference_price(entry_lim or or_high, atr) if entry_lim else None
        candidates_raw.append({
            "symbol": sym,
            "asset_id": u["asset_id"],
            "or_open": snap["or_open"],
            "or_high": or_high,
            "or_low": snap["or_low"],
            "or_close": snap["or_close"],
            "or_volume": snap["or_volume"],
            "rvol": rv,
            "is_bullish": snap["is_bullish"],
            "atr14": atr,
            "entry_limit": entry_lim,
            "stop_reference": stop_ref,
            "prior_close": u["prior_close"],
        })

    # Rank by RVOL desc, then asset_id asc for stable tie-break; take top 20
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
                    (id, session_id, symbol, asset_id, or_open, or_high, or_low, or_close,
                     or_volume, rvol, rvol_rank, is_bullish, atr14, entry_limit, stop_reference,
                     source, observed_at, finalized_at)
                VALUES
                    (:id, :sid, :symbol, :asset_id, :or_open, :or_high, :or_low, :or_close,
                     :or_volume, :rvol, :rvol_rank, :is_bullish, :atr14, :entry_limit,
                     :stop_reference, :source, now(), now())
                ON CONFLICT (session_id, symbol) DO NOTHING
            """),
            dict(
                id=or_id, sid=session_id, symbol=c["symbol"], asset_id=c["asset_id"],
                or_open=str(c["or_open"]), or_high=str(c["or_high"]),
                or_low=str(c["or_low"]), or_close=str(c["or_close"]),
                or_volume=c["or_volume"],
                rvol=str(c["rvol"]), rvol_rank=c["rvol_rank"],
                is_bullish=c["is_bullish"],
                atr14=str(c["atr14"]),
                entry_limit=str(c["entry_limit"]) if c["entry_limit"] else None,
                stop_reference=str(c["stop_reference"]) if c["stop_reference"] else None,
                source=settings.ALTOGUARDA_PAPER_MARKET_DATA_FEED,
            ),
        )
    await db.execute(
        text("UPDATE orb_sessions SET frozen_at=now(), candidate_count=:n WHERE id=:sid"),
        dict(n=len(top20), sid=session_id),
    )
    await db.commit()
    logger.info("candidates_frozen session_id=%s count=%d", session_id[:16], len(top20))
    return top20


# ---------------------------------------------------------------------------
# Signal processing and order submission
# ---------------------------------------------------------------------------

def _position_id(session_id: str, symbol: str) -> str:
    raw = json.dumps(["ORB", session_id, symbol], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


async def process_breakout_signal(
    session_id: str,
    candidate: dict,
    trigger_price: Decimal,
    trigger_time: datetime,
    observed_at: datetime,
    account: dict,
    client: httpx.AsyncClient,
    session_close: datetime,
    finalized_at: datetime,
) -> None:
    """Evaluate a breakout signal and submit an entry order if eligible."""
    global _session_entries, _active_positions

    sym = candidate["symbol"]

    # Guard: one entry per symbol per session
    if sym in _session_entries:
        return

    # Guard: entry window
    eligible, reason = alt_orb.is_entry_eligible(
        {"is_bullish": candidate["is_bullish"]}, observed_at, session_close, finalized_at
    )
    if not eligible:
        logger.info("signal_rejected symbol=%s reason=%s", sym, reason)
        return

    # Guard: entry limit must exist (ATR bracket valid)
    entry_limit = candidate.get("entry_limit")
    if not entry_limit:
        logger.info("signal_rejected symbol=%s reason=NO_ENTRY_LIMIT", sym)
        return

    # Guard: trigger price must be within reasonable chase
    if trigger_price > entry_limit:
        logger.info("signal_rejected symbol=%s reason=PRICE_EXCEEDS_LIMIT trigger=%s limit=%s",
                    sym, trigger_price, entry_limit)
        return

    # Compute allocation
    with localcontext() as ctx:
        ctx.prec = 60
        equity = account["equity"]
        cash_free = account["cash"]
        stop_ref = candidate["stop_reference"]
        or_volume = candidate["or_volume"]

        # Open risk from active ORB positions
        open_risk = sum(
            Decimal(str(p.get("planned_risk_usd", 0)))
            for p in _active_positions.values()
            if p.get("state") not in ("CLOSED", "CANCELED", "REJECTED")
        )

        # Symbol used (existing notional for this symbol)
        sym_used = sum(
            Decimal(str(p.get("planned_entry_price", 0))) * p.get("planned_quantity", 0)
            for p in _active_positions.values()
            if p.get("symbol") == sym and p.get("state") not in ("CLOSED", "CANCELED", "REJECTED")
        )

        # Gross used
        gross_used = sum(
            Decimal(str(p.get("planned_entry_price", 0))) * p.get("planned_quantity", 0)
            for p in _active_positions.values()
            if p.get("state") not in ("CLOSED", "CANCELED", "REJECTED")
        )

        alloc = orb_portfolio.allocate(
            equity=equity,
            cash_free=cash_free,
            open_risk_usd=open_risk,
            symbol_used_usd=sym_used,
            gross_used_usd=gross_used,
            worst_entry_price=entry_limit,
            stop_price=stop_ref,
            or_volume=or_volume,
            capital_ceiling=settings.ALTOGUARDA_PAPER_MAX_ALLOCATED_CAPITAL_USD,
        )

    if alloc.quantity <= 0:
        logger.info("signal_rejected symbol=%s reason=ZERO_QUANTITY binding=%s",
                    sym, alloc.binding_constraint)
        return

    position_id = _position_id(session_id, sym)
    planned_risk = (entry_limit - stop_ref) * alloc.quantity

    async with _sessions.begin() as db:
        # Atomic advisory lock to serialize concurrent signals
        locked = await db.scalar(
            text("SELECT pg_try_advisory_xact_lock(hashtext(:key))"),
            {"key": f"orb-entry:{session_id}"},
        )
        if not locked:
            logger.warning("signal_lock_contention symbol=%s", sym)
            return

        # Double-check no entry was accepted while we waited
        existing = await db.scalar(
            text("SELECT state FROM orb_positions WHERE id=:pid"), {"pid": position_id}
        )
        if existing:
            logger.info("signal_duplicate symbol=%s existing_state=%s", sym, existing)
            return

        # Persist reservation
        await db.execute(
            text("""
                INSERT INTO orb_reservations
                    (id, session_id, scope, account_id, symbol, cash_hold_usd,
                     risk_hold_usd, notional_usd, position_id, state)
                VALUES (:id, :sid, :scope, :acct, :symbol, :cash, :risk, :notional, :pid, 'PENDING')
            """),
            dict(
                id=hashlib.sha256(f"res:{position_id}".encode()).hexdigest(),
                sid=session_id,
                scope=settings.gate_scope,
                acct=settings.ALTOGUARDA_PAPER_ACCOUNT_ID,
                symbol=sym,
                cash=str(entry_limit * alloc.quantity),
                risk=str(planned_risk),
                notional=str(entry_limit * alloc.quantity),
                pid=position_id,
            ),
        )

        # Persist position intent
        await db.execute(
            text("""
                INSERT INTO orb_positions
                    (id, session_id, scope, account_id, symbol, asset_id, state,
                     signal_id, planned_quantity, planned_entry_price, planned_stop_price,
                     planned_risk_usd, strategy_version, config_digest)
                VALUES (:id, :sid, :scope, :acct, :symbol, :asset_id, 'RESERVED',
                        :signal_id, :qty, :entry, :stop, :risk, :version, :digest)
            """),
            dict(
                id=position_id, sid=session_id, scope=settings.gate_scope,
                acct=settings.ALTOGUARDA_PAPER_ACCOUNT_ID,
                symbol=sym, asset_id=candidate["asset_id"],
                signal_id=alt_orb.signal_id(
                    trigger_time.date(), sym, trigger_time, candidate["or_high"],
                    settings.ALTOGUARDA_PAPER_MARKET_DATA_FEED,
                ),
                qty=alloc.quantity, entry=str(entry_limit), stop=str(stop_ref),
                risk=str(planned_risk),
                version=f"{alt_orb.ID}.{alt_orb.VERSION}",
                digest=alt_orb.config()["digest"],
            ),
        )

        # Persist entry command (BEFORE broker POST)
        await db.execute(
            text("""
                INSERT INTO orb_commands (id, position_id, command_type, payload, submitted_at)
                VALUES (:id, :pid, 'ENTRY', :payload, now())
            """),
            dict(
                id=position_id,
                pid=position_id,
                payload=json.dumps({
                    "symbol": sym, "qty": alloc.quantity,
                    "limit_price": str(entry_limit), "side": "buy",
                    "type": "limit", "time_in_force": "day",
                    "client_order_id": position_id,
                }),
            ),
        )

    # Mark entry as in-flight locally BEFORE broker POST
    _session_entries.add(sym)
    _active_positions[position_id] = {
        "symbol": sym, "asset_id": candidate["asset_id"],
        "state": "SUBMITTED", "planned_quantity": alloc.quantity,
        "planned_entry_price": float(entry_limit),
        "planned_stop_price": float(stop_ref),
        "planned_risk_usd": float(planned_risk),
        "atr14": float(candidate["atr14"]),
        "broker_order_id": None,
    }

    # POST limit order to Alpaca
    try:
        order_payload = {
            "symbol": sym,
            "qty": str(alloc.quantity),
            "side": "buy",
            "type": "limit",
            "time_in_force": "day",
            "limit_price": str(entry_limit),
            "client_order_id": position_id,
        }
        r = await client.post(f"{PAPER_BASE}/v2/orders", json=order_payload)
        r.raise_for_status()
        order_data = r.json()
        broker_order_id = order_data.get("id", "")

        async with _sessions.begin() as db:
            await db.execute(
                text("UPDATE orb_positions SET state='SUBMITTED', broker_order_id=:oid, submitted_at=now() WHERE id=:pid"),
                {"oid": broker_order_id, "pid": position_id},
            )

        _active_positions[position_id]["broker_order_id"] = broker_order_id
        _active_positions[position_id]["state"] = "SUBMITTED"
        logger.info("order_submitted symbol=%s qty=%d limit=%s broker_id=%s",
                    sym, alloc.quantity, entry_limit, broker_order_id[:8] if broker_order_id else "?")

        # Schedule 10s cancellation if unfilled
        asyncio.create_task(
            _cancel_if_unfilled(position_id, broker_order_id, sym, client),
            name=f"cancel-{sym}",
        )

    except Exception as exc:
        logger.error("order_submit_failed symbol=%s err=%s", sym, exc)
        # Revert session entry mark so symbol stays eligible for a new signal
        _session_entries.discard(sym)
        _active_positions.pop(position_id, None)
        async with _sessions.begin() as db:
            await db.execute(
                text("UPDATE orb_positions SET state='RECOVERING' WHERE id=:pid"),
                {"pid": position_id},
            )


async def _cancel_if_unfilled(
    position_id: str, broker_order_id: str, sym: str, client: httpx.AsyncClient
) -> None:
    """Cancel an unfilled entry order after 10 seconds."""
    ttl = settings.ALPACA_CONNECT_TIMEOUT_SECONDS  # reuse; real TTL is 10s
    await asyncio.sleep(10)
    pos = _active_positions.get(position_id, {})
    if pos.get("state") not in ("SUBMITTED",):
        return  # already filled or canceled
    try:
        r = await client.delete(f"{PAPER_BASE}/v2/orders/{broker_order_id}")
        if r.status_code in (200, 204):
            logger.info("entry_canceled symbol=%s broker_id=%s", sym, broker_order_id[:8])
            async with _sessions.begin() as db:
                await db.execute(
                    text("UPDATE orb_positions SET state='CANCELED', closed_at=now() WHERE id=:pid"),
                    {"pid": position_id},
                )
                await db.execute(
                    text("UPDATE orb_reservations SET state='RELEASED', released_at=now() WHERE position_id=:pid"),
                    {"pid": position_id},
                )
            _active_positions[position_id]["state"] = "CANCELED"
            # Remove from session entries so symbol is NOT eligible again
            # (we had an accepted order — per mandate §10 no second entry after accepted order)
        elif r.status_code == 422:
            # Already filled — will be handled by fill event
            pass
    except Exception as exc:
        logger.warning("cancel_failed symbol=%s err=%s", sym, exc)


# ---------------------------------------------------------------------------
# Fill handling
# ---------------------------------------------------------------------------

async def handle_fill(fill_event: dict, client: httpx.AsyncClient) -> None:
    """Process a broker fill event: submit stop-market protection."""
    broker_order_id = fill_event.get("order", {}).get("id", "")
    filled_qty = fill_event.get("qty", 0)
    fill_price_str = fill_event.get("price", "0")

    # Find position by broker_order_id
    position_id = None
    for pid, pos in _active_positions.items():
        if pos.get("broker_order_id") == broker_order_id:
            position_id = pid
            break

    if not position_id:
        logger.warning("fill_no_position broker_id=%s", broker_order_id[:8] if broker_order_id else "?")
        return

    pos = _active_positions[position_id]
    sym = pos["symbol"]
    atr = Decimal(str(pos["atr14"]))

    with localcontext() as ctx:
        ctx.prec = 60
        fill_price = Decimal(str(fill_price_str))
        filled_qty_int = int(filled_qty)
        actual_stop = alt_orb.stop_reference_price(fill_price, atr)

    # Update position state
    async with _sessions.begin() as db:
        await db.execute(
            text("""UPDATE orb_positions
                SET state='FILLED', actual_quantity=:qty, actual_avg_entry=:price,
                    actual_stop_price=:stop, filled_at=now()
                WHERE id=:pid"""),
            dict(qty=filled_qty_int, price=str(fill_price), stop=str(actual_stop), pid=position_id),
        )
        # Persist stop command intent BEFORE posting
        stop_cmd_id = hashlib.sha256(f"stop:{position_id}".encode()).hexdigest()[:32]
        await db.execute(
            text("""INSERT INTO orb_commands (id, position_id, command_type, payload, submitted_at)
                 VALUES (:id, :pid, 'STOP', :payload, now())"""),
            dict(
                id=stop_cmd_id, pid=position_id,
                payload=json.dumps({
                    "symbol": sym, "qty": filled_qty_int,
                    "stop_price": str(actual_stop), "side": "sell",
                    "type": "stop", "time_in_force": "day",
                }),
            ),
        )

    _active_positions[position_id]["state"] = "FILLED"
    _active_positions[position_id]["actual_quantity"] = filled_qty_int
    _active_positions[position_id]["actual_stop"] = float(actual_stop)

    # POST stop-market sell order
    try:
        stop_payload = {
            "symbol": sym,
            "qty": str(filled_qty_int),
            "side": "sell",
            "type": "stop",
            "time_in_force": "day",
            "stop_price": str(actual_stop),
            "client_order_id": stop_cmd_id,
        }
        r = await client.post(f"{PAPER_BASE}/v2/orders", json=stop_payload)
        r.raise_for_status()
        stop_order = r.json()
        stop_order_id = stop_order.get("id", "")

        async with _sessions.begin() as db:
            await db.execute(
                text("UPDATE orb_positions SET state='PROTECTED', stop_order_id=:soid, protected_at=now() WHERE id=:pid"),
                {"soid": stop_order_id, "pid": position_id},
            )
            await db.execute(
                text("UPDATE orb_commands SET terminal_state='SUBMITTED' WHERE id=:id"),
                {"id": stop_cmd_id},
            )
            await db.execute(
                text("UPDATE orb_reservations SET state='CONSUMED' WHERE position_id=:pid"),
                {"pid": position_id},
            )

        _active_positions[position_id]["state"] = "PROTECTED"
        _active_positions[position_id]["stop_order_id"] = stop_order_id
        logger.info("position_protected symbol=%s stop=%s qty=%d",
                    sym, actual_stop, filled_qty_int)

    except Exception as exc:
        logger.error("stop_submit_failed symbol=%s err=%s — quarantining", sym, exc)
        async with _sessions.begin() as db:
            await db.execute(
                text("UPDATE orb_positions SET state='RECOVERING' WHERE id=:pid"),
                {"pid": position_id},
            )
        _active_positions[position_id]["state"] = "RECOVERING"
        # Attempt recovery: market sell
        asyncio.create_task(
            _emergency_close(position_id, sym, filled_qty_int, client),
            name=f"emergency-{sym}",
        )


async def _emergency_close(
    position_id: str, sym: str, qty: int, client: httpx.AsyncClient
) -> None:
    """Emergency market close when stop submission failed."""
    for attempt in range(3):
        await asyncio.sleep(2 ** attempt)
        try:
            r = await client.post(f"{PAPER_BASE}/v2/orders", json={
                "symbol": sym, "qty": str(qty), "side": "sell",
                "type": "market", "time_in_force": "day",
            })
            r.raise_for_status()
            logger.warning("emergency_close_submitted symbol=%s attempt=%d", sym, attempt)
            return
        except Exception as exc:
            logger.error("emergency_close_failed symbol=%s attempt=%d err=%s", sym, attempt, exc)


# ---------------------------------------------------------------------------
# EOD liquidation
# ---------------------------------------------------------------------------

async def eod_liquidation(session_id: str, client: httpx.AsyncClient) -> None:
    """Cancel outstanding entries; market-close all protected positions."""
    logger.info("eod_liquidation_start session_id=%s", session_id[:16])

    for position_id, pos in list(_active_positions.items()):
        state = pos.get("state")
        sym = pos["symbol"]

        if state == "SUBMITTED":
            # Cancel unfilled entry
            bid = pos.get("broker_order_id")
            if bid:
                try:
                    r = await client.delete(f"{PAPER_BASE}/v2/orders/{bid}")
                    logger.info("eod_cancel_entry symbol=%s status=%d", sym, r.status_code)
                except Exception as exc:
                    logger.warning("eod_cancel_failed symbol=%s err=%s", sym, exc)

        elif state in ("PROTECTED", "PARTIAL_FILLED", "RECOVERING"):
            qty = pos.get("actual_quantity") or pos.get("planned_quantity", 0)
            if not qty:
                continue
            # Cancel existing stop first
            stop_oid = pos.get("stop_order_id")
            if stop_oid:
                try:
                    await client.delete(f"{PAPER_BASE}/v2/orders/{stop_oid}")
                except Exception:
                    pass
            # Submit market sell
            try:
                exit_id = hashlib.sha256(f"exit:{position_id}".encode()).hexdigest()[:32]
                async with _sessions.begin() as db:
                    await db.execute(
                        text("""INSERT INTO orb_commands (id, position_id, command_type, payload, submitted_at)
                             VALUES (:id, :pid, 'EXIT', :payload, now()) ON CONFLICT DO NOTHING"""),
                        dict(id=exit_id, pid=position_id,
                             payload=json.dumps({"symbol": sym, "qty": qty, "type": "market"})),
                    )
                    await db.execute(
                        text("UPDATE orb_positions SET state='EXITING' WHERE id=:pid"),
                        {"pid": position_id},
                    )

                r = await client.post(f"{PAPER_BASE}/v2/orders", json={
                    "symbol": sym, "qty": str(qty), "side": "sell",
                    "type": "market", "time_in_force": "day",
                    "client_order_id": exit_id,
                })
                r.raise_for_status()
                _active_positions[position_id]["state"] = "EXITING"
                logger.info("eod_exit_submitted symbol=%s qty=%d", sym, qty)
            except Exception as exc:
                logger.error("eod_exit_failed symbol=%s err=%s", sym, exc)

    logger.info("eod_liquidation_complete session_id=%s", session_id[:16])


# ---------------------------------------------------------------------------
# Session orchestrator
# ---------------------------------------------------------------------------

async def _wait_until(target: datetime) -> None:
    """Sleep until wall-clock reaches target (UTC)."""
    now = datetime.now(UTC)
    if target > now:
        await asyncio.sleep((target - now).total_seconds())


def _today_et() -> date:
    return datetime.now(ET).date()


def _et(d: date, t: time) -> datetime:
    return datetime.combine(d, t, tzinfo=ET).astimezone(UTC)


async def run_session(session_date: date) -> None:
    """Run one full trading session for ALT-ORB-01."""
    global _session_entries, _active_positions, _or_data, _candidates, _session_id, _new_entries_open

    if not _authorized():
        logger.error("ORB_SESSION_NOT_AUTHORIZED")
        return

    # Reset per-session state
    _session_entries = set()
    _active_positions = {}
    _or_data = {}
    _candidates = []
    _session_id = None
    _new_entries_open = True

    logger.info("orb_session_start date=%s", session_date)

    async with _alpaca_client() as client:
        # Verify account identity
        account = await _get_account(client)
        expected = settings.ALTOGUARDA_PAPER_ACCOUNT_ID
        if account.get("id") != expected and account.get("account_number") != expected:
            logger.error("ACCOUNT_IDENTITY_MISMATCH expected=%s got=%s",
                         expected[:8], str(account.get("id", ""))[:8])
            return

        # PRE-MARKET: build universe, fetch OR baseline
        universe = await build_universe(session_date, client)
        if not universe:
            logger.warning("EMPTY_UNIVERSE session=%s", session_date)
            return

        symbols = [u["symbol"] for u in universe]
        baseline = await fetch_or_baseline(symbols, session_date, client)
        symbols_with_baseline = [s for s in symbols if s in baseline]
        logger.info("universe=%d symbols_with_baseline=%d", len(symbols), len(symbols_with_baseline))

        # Persist session to DB
        async with _sessions.begin() as db:
            _session_id = await persist_session(db, session_date, universe, "iex")

        # Determine session times
        or_start = _et(session_date, time(9, 30))
        or_end = _et(session_date, time(9, 35))
        finalize_target = _et(session_date, time(9, 35, 30))
        finalize_deadline = _et(session_date, time(9, 36))
        # Use 16:00 as default close; a real implementation fetches the exchange calendar
        session_close = _et(session_date, time(16, 0))
        entry_cutoff = session_close - timedelta(minutes=30)
        eod_liq_start = session_close - timedelta(minutes=15)

        # Connect IEX stream
        try:
            from app.brokers.orb_stream import ORBStream, BreakoutEvent
        except ImportError:
            logger.warning("orb_stream not available — using REST polling only")
            ORBStream = None

        stream = None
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

        # Wait for OR window to open
        await _wait_until(or_start)
        logger.info("or_window_open")

        # Wait for OR window to close
        await _wait_until(finalize_target)
        logger.info("or_window_closed — finalizing")

        # Collect OR data from stream accumulators; fall back to REST
        if stream:
            for sym in symbols_with_baseline:
                snap = stream.get_opening_range(sym)
                if snap:
                    _or_data[sym] = {
                        "or_open": snap.or_open, "or_high": snap.or_high,
                        "or_low": snap.or_low, "or_close": snap.or_close,
                        "or_volume": snap.or_volume, "is_bullish": snap.is_bullish,
                    }
        else:
            # REST fallback: fetch 1-min bars for 09:30-09:35
            from app.brokers import orb_stream as _orb_stream_mod
            for sym in symbols_with_baseline:
                try:
                    snap = await _orb_stream_mod.fetch_rest_opening_range(
                        sym, session_date, settings.ALPACA_KEY_ID, settings.ALPACA_SECRET_KEY
                    )
                    if snap:
                        _or_data[sym] = {
                            "or_open": snap.or_open, "or_high": snap.or_high,
                            "or_low": snap.or_low, "or_close": snap.or_close,
                            "or_volume": snap.or_volume, "is_bullish": snap.is_bullish,
                        }
                except Exception as exc:
                    logger.debug("rest_or_failed sym=%s err=%s", sym, exc)

        # Finalize candidates
        async with _sessions.begin() as db:
            _candidates = await finalize_candidates(db, _session_id, _or_data, baseline, universe)

        finalized_at = datetime.now(UTC)

        if stream:
            for c in _candidates:
                stream.finalize_opening_range(c["symbol"])

        logger.info("candidates_finalized count=%d", len(_candidates))

        # Monitor for entry cutoff
        await _wait_until(entry_cutoff)
        _new_entries_open = False
        logger.info("entry_window_closed — no new entries")

        # EOD liquidation
        await _wait_until(eod_liq_start)
        await eod_liquidation(_session_id, client)

        # Wait for session close + 5 min for final reconciliation
        await _wait_until(session_close + timedelta(minutes=5))

        # Final reconcile: check for any residual positions
        try:
            r = await client.get(f"{PAPER_BASE}/v2/positions")
            r.raise_for_status()
            open_positions = r.json()
            strategy_syms = {pos["symbol"] for pos in _active_positions.values()
                             if pos.get("state") not in ("CLOSED", "CANCELED", "REJECTED")}
            for p in open_positions:
                if p.get("symbol") in strategy_syms:
                    logger.error("RESIDUAL_POSITION_AFTER_CLOSE symbol=%s qty=%s",
                                 p["symbol"], p.get("qty"))
        except Exception as exc:
            logger.warning("post_session_reconcile_error err=%s", exc)

        if stream and "stream_task" in dir():
            stream_task.cancel()
            try:
                await stream_task
            except asyncio.CancelledError:
                pass

    logger.info("orb_session_complete date=%s", session_date)


# ---------------------------------------------------------------------------
# Main entrypoint
# ---------------------------------------------------------------------------

async def main() -> None:
    """Main loop — runs every trading day."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    if not _authorized():
        logger.error("ORB_NOT_AUTHORIZED — check ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED and account config")
        return

    logger.info("orb_worker_start version=%s.%s", alt_orb.ID, alt_orb.VERSION)

    while True:
        now_et = datetime.now(ET)
        today = now_et.date()

        # Simple weekday check; a real implementation fetches the exchange calendar
        if now_et.weekday() >= 5:  # Saturday=5, Sunday=6
            next_open = now_et + timedelta(days=(7 - now_et.weekday()))
            wait_secs = (datetime.combine(next_open.date(), time(8, 0), ET) - now_et).total_seconds()
            logger.info("market_closed weekend — sleeping %.0fs", wait_secs)
            await asyncio.sleep(max(wait_secs, 60))
            continue

        # If before market open, wait until 08:00 ET pre-market prep time
        market_open_et = datetime.combine(today, time(8, 0), ET)
        if now_et < market_open_et:
            wait = (market_open_et - now_et).total_seconds()
            logger.info("pre_market_wait %.0fs", wait)
            await asyncio.sleep(wait)

        # If after market close (16:30), wait until next day
        market_done_et = datetime.combine(today, time(16, 30), ET)
        if now_et >= market_done_et:
            next_day = today + timedelta(days=1)
            next_open = datetime.combine(next_day, time(8, 0), ET)
            wait = (next_open - now_et).total_seconds()
            logger.info("post_market_wait %.0fs until next session", wait)
            await asyncio.sleep(max(wait, 60))
            continue

        try:
            await run_session(today)
        except Exception as exc:
            logger.exception("session_error date=%s err=%s", today, exc)

        # After session, sleep until next day
        tomorrow = today + timedelta(days=1)
        next_open = datetime.combine(tomorrow, time(8, 0), ET)
        wait = (next_open - datetime.now(ET)).total_seconds()
        await asyncio.sleep(max(wait, 60))


if __name__ == "__main__":
    asyncio.run(main())
