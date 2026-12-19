"""Live data endpoints — real-time Alpaca account, positions, and worker status.

Designed for dashboard polling (every 5-10 seconds). All three endpoints
proxy Alpaca REST directly so the UI always gets current prices and equity,
not stale DB values.

Authentication: same AGENT_API_KEY as intelligence-export.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import AsyncGenerator
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import bindparam, text

from app.config import settings
from app.database import async_session_factory

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/api/v1/live", tags=["live"])

# ---------------------------------------------------------------------------
# Rate limiting — simple in-process token bucket per client IP.
# Protects the Alpaca API proxy from client abuse (200 req/min Alpaca limit).
# Dashboard polls at 5-30s intervals so 30 req/min is generous for real use.
# ---------------------------------------------------------------------------
import time as _time  # noqa: E402
from collections import defaultdict  # noqa: E402

_rate_buckets: dict[str, list[float]] = defaultdict(list)
_RATE_WINDOW = 60.0  # seconds
_RATE_LIMIT_N = 30  # max requests per window per IP


def _check_rate_limit(request: Request) -> None:
    """Sliding-window rate limiter: 30 requests per 60 seconds per client IP."""
    client_ip = request.client.host if request.client else "unknown"
    now = _time.monotonic()
    # Evict timestamps outside the window; keep only recent ones
    recent = [t for t in _rate_buckets[client_ip] if now - t < _RATE_WINDOW]
    if len(recent) >= _RATE_LIMIT_N:
        raise HTTPException(
            status_code=429,
            detail={"error": "RATE_LIMITED", "detail": f"Max {_RATE_LIMIT_N} requests per minute"},
        )
    # Record this request BEFORE evicting empty bucket keys — previous fix had a bug:
    # deleting the key then returning without recording meant every subsequent request
    # saw an empty bucket and bypassed the limiter permanently.
    recent.append(now)
    _rate_buckets[client_ip] = recent
    # Evict the bucket itself only after recording, on a future request when it goes stale
    # (len==1 means only the current request; will be evicted next window naturally)


_bearer = HTTPBearer(auto_error=False)

_ET = ZoneInfo("America/New_York")  # handles DST correctly (EST=UTC-5, EDT=UTC-4)


def _require_reader(
    key: str | None = Header(None, alias="X-API-Key"),
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> None:
    supplied = key or (credentials.credentials if credentials else "")
    agent_key = getattr(settings, "AGENT_API_KEY", "") or ""
    if not agent_key:
        raise HTTPException(
            503, {"error": "EXPORT_NOT_CONFIGURED", "detail": "AGENT_API_KEY not set"}
        )
    if not supplied or not secrets.compare_digest(supplied.encode(), agent_key.encode()):
        raise HTTPException(
            401, {"error": "UNAUTHORIZED", "detail": "Valid AGENT_API_KEY required"}
        )


def _alpaca_headers() -> dict[str, str]:
    key = getattr(settings, "ALPACA_KEY_ID", "")
    secret = getattr(settings, "ALPACA_SECRET_KEY", "")
    if not key or not secret:
        raise HTTPException(
            503,
            {
                "error": "ALPACA_NOT_CONFIGURED",
                "detail": "ALPACA_KEY_ID / ALPACA_SECRET_KEY not set on this service",
            },
        )
    return {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}


def _base() -> str:
    return getattr(settings, "ALPACA_BASE_URL", "https://paper-api.alpaca.markets")


def _now_utc() -> str:
    return datetime.now(UTC).isoformat()


def _now_et() -> datetime:
    return datetime.now(_ET)


# ---------------------------------------------------------------------------
# GET /api/v1/live/account
# ---------------------------------------------------------------------------


@router.get("/account", dependencies=[Depends(_require_reader), Depends(_check_rate_limit)])
async def get_live_account() -> dict[str, Any]:
    """Current account equity, buying power, and day P&L from Alpaca."""
    headers = _alpaca_headers()
    async with httpx.AsyncClient(timeout=8) as c:
        r = await c.get(f"{_base()}/v2/account", headers=headers)
    if r.status_code != 200:
        logger.warning("alpaca_error status=%d body=%s", r.status_code, r.text[:200])
        raise HTTPException(
            502,
            {
                "error": "ALPACA_UPSTREAM_ERROR",
                "detail": "Alpaca API returned an error. Check server logs.",
            },
        )
    a = r.json()
    equity = float(a.get("equity") or 0)
    last_equity = float(a.get("last_equity") or equity)
    day_pnl = round(equity - last_equity, 2)
    day_pnl_pct = round((day_pnl / last_equity * 100) if last_equity else 0, 3)
    return {
        "equity": round(equity, 2),
        "cash": round(float(a.get("cash") or 0), 2),
        "buying_power": round(float(a.get("buying_power") or 0), 2),
        "portfolio_value": round(float(a.get("portfolio_value") or equity), 2),
        "day_pnl": day_pnl,
        "day_pnl_pct": day_pnl_pct,
        "daytrade_count": int(a.get("daytrade_count") or 0),
        "pattern_day_trader": bool(a.get("pattern_day_trader")),
        "account_number": a.get("account_number", ""),
        "status": a.get("status", ""),
        "as_of": _now_utc(),
    }


# ---------------------------------------------------------------------------
# GET /api/v1/live/positions
# ---------------------------------------------------------------------------


@router.get("/positions", dependencies=[Depends(_require_reader), Depends(_check_rate_limit)])
async def get_live_positions() -> dict[str, Any]:
    """All open positions with live prices and ORB strategy context (stop, state, session)."""
    headers = _alpaca_headers()
    async with httpx.AsyncClient(timeout=8) as c:
        r = await c.get(f"{_base()}/v2/positions", headers=headers)
    if r.status_code != 200:
        logger.warning("alpaca_error status=%d body=%s", r.status_code, r.text[:200])
        raise HTTPException(
            502,
            {
                "error": "ALPACA_UPSTREAM_ERROR",
                "detail": "Alpaca API returned an error. Check server logs.",
            },
        )
    broker_positions = r.json()
    if not isinstance(broker_positions, list):
        logger.warning("alpaca_positions_unexpected_format body=%s", str(broker_positions)[:200])
        raise HTTPException(
            502,
            {
                "error": "ALPACA_UPSTREAM_ERROR",
                "detail": "Alpaca API returned an error. Check server logs.",
            },
        )

    # Enrich with ORB DB context (stop price, state, session date)
    symbols = [p.get("symbol") for p in broker_positions if p.get("symbol")]
    orb_ctx: dict[str, dict[str, Any]] = {}
    if symbols:
        scope = getattr(settings, "gate_scope", "paper")
        async with async_session_factory() as db:
            rows = (
                (
                    await db.execute(
                        text("""
                    SELECT p.symbol, p.state, p.actual_stop_price,
                           p.stop_order_id, s.session AS session_date
                    FROM   orb_positions p
                    JOIN   orb_sessions s ON s.id = p.session_id
                    WHERE  p.symbol IN :syms
                      AND  s.scope  = :scope
                      AND  p.state NOT IN ('CLOSED','CANCELED','REJECTED')
                    ORDER  BY p.created_at DESC
                """).bindparams(bindparam("syms", expanding=True)),
                        {"syms": symbols, "scope": scope},
                    )
                )
                .mappings()
                .all()
            )
        for r_row in rows:
            sym = r_row["symbol"]
            if sym not in orb_ctx:  # keep most recent
                orb_ctx[sym] = {
                    "orb_state": r_row["state"],
                    "stop_price": float(r_row["actual_stop_price"])
                    if r_row["actual_stop_price"]
                    else None,
                    "session_date": str(r_row["session_date"]) if r_row["session_date"] else None,
                }

    result = []
    for p in broker_positions:
        sym = p.get("symbol", "")
        qty = float(p.get("qty") or 0)
        entry = float(p.get("avg_entry_price") or 0)
        current = float(p.get("current_price") or 0)
        unrealized = float(p.get("unrealized_pl") or 0)
        unrealized_pct = float(p.get("unrealized_plpc") or 0) * 100
        market_val = float(p.get("market_value") or 0)
        cost_basis = float(p.get("cost_basis") or 0)
        ctx = orb_ctx.get(sym, {})
        stop = ctx.get("stop_price")
        result.append(
            {
                "symbol": sym,
                "qty": int(qty),
                "side": p.get("side", "long"),
                "avg_entry_price": round(entry, 4),
                "current_price": round(current, 4),
                "unrealized_pnl": round(unrealized, 2),
                "unrealized_pnl_pct": round(unrealized_pct, 3),
                "market_value": round(market_val, 2),
                "cost_basis": round(cost_basis, 2),
                "orb_state": ctx.get("orb_state"),  # PROTECTED, EXITING, etc.
                "stop_price": stop,
                "risk_to_stop": round(current - stop, 4) if stop else None,
                "session_date": ctx.get("session_date"),
                "is_orb_position": sym in orb_ctx,
            }
        )

    total_unrealized = sum(p["unrealized_pnl"] for p in result)
    return {
        "positions": result,
        "count": len(result),
        "total_unrealized_pnl": round(total_unrealized, 2),
        "as_of": _now_utc(),
    }


# ---------------------------------------------------------------------------
# GET /api/v1/live/market/snapshots — batch multi-symbol snapshot (reader key)
# ---------------------------------------------------------------------------

_DATA_API = "https://data.alpaca.markets"


@router.get(
    "/market/snapshots",
    operation_id="getMarketSnapshots",
    dependencies=[Depends(_require_reader), Depends(_check_rate_limit)],
)
async def get_market_snapshots(
    symbols: str,
    request: Request,
) -> dict[str, Any]:
    """Batch snapshot: latest trade, bid/ask, daily bar, prev day bar for up to 50 symbols.

    Pass symbols as a comma-separated query string: ?symbols=SPY,QQQ,NVDA
    Returns per-symbol price, change%, bid/ask, and OHLCV — works off-market.
    """
    sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    if not sym_list:
        raise HTTPException(
            422, {"error": "SYMBOLS_REQUIRED", "detail": "At least one symbol required"}
        )
    if len(sym_list) > 50:
        raise HTTPException(
            422, {"error": "TOO_MANY_SYMBOLS", "detail": "Maximum 50 symbols per request"}
        )
    import re as _re
    _sym_re = _re.compile(r"^[A-Z][A-Z0-9./]{0,8}$")
    invalid = [s for s in sym_list if not _sym_re.match(s)]
    if invalid:
        raise HTTPException(
            422, {"error": "INVALID_SYMBOL", "detail": f"Invalid symbols: {invalid}"}
        )

    feed = getattr(settings, "ALPACA_DATA_FEED", "iex")
    headers = _alpaca_headers()
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(
            f"{_DATA_API}/v2/stocks/snapshots",
            headers=headers,
            params={"symbols": ",".join(sym_list), "feed": feed},
        )
    if r.status_code != 200:
        logger.warning("alpaca_snapshot_error status=%d body=%s", r.status_code, r.text[:200])
        raise HTTPException(
            502, {"error": "ALPACA_UPSTREAM_ERROR", "detail": "Alpaca snapshot API error"}
        )

    data = r.json()
    items = []
    for sym in sym_list:
        snap = data.get(sym)
        if not isinstance(snap, dict):
            continue
        lt = snap.get("latestTrade") or {}
        lq = snap.get("latestQuote") or {}
        db_ = snap.get("dailyBar") or {}
        pb = snap.get("prevDailyBar") or {}
        try:
            last_price = float(lt.get("p") or 0)
            prev_close = float(pb.get("c") or 0)
            denom = prev_close or 1
            change_pct = round((last_price - prev_close) / denom * 100, 4) if prev_close else None
            change_usd = round(last_price - prev_close, 4) if prev_close else None
            items.append({
                "symbol": sym,
                "lastPrice": last_price or None,
                "lastTradeAt": lt.get("t"),
                "bidPrice": float(lq["bp"]) if lq.get("bp") is not None else None,
                "askPrice": float(lq["ap"]) if lq.get("ap") is not None else None,
                "quoteAt": lq.get("t"),
                "dailyOpen": float(db_["o"]) if db_.get("o") is not None else None,
                "dailyHigh": float(db_["h"]) if db_.get("h") is not None else None,
                "dailyLow": float(db_["l"]) if db_.get("l") is not None else None,
                "dailyClose": float(db_["c"]) if db_.get("c") is not None else None,
                "dailyVolume": int(db_["v"]) if db_.get("v") is not None else None,
                "prevClose": prev_close or None,
                "changePct": change_pct,
                "changeUsd": change_usd,
            })
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            continue
    return {
        "items": items,
        "count": len(items),
        "feed": feed.upper(),
        "as_of": _now_utc(),
    }


# ---------------------------------------------------------------------------
# GET /api/v1/live/orb/session  — today's session summary + stats
# ---------------------------------------------------------------------------


@router.get("/orb/session", dependencies=[Depends(_require_reader), Depends(_check_rate_limit)])
async def get_orb_session() -> dict[str, Any]:
    """Today's ORB session: phase, stats counters, and realized P&L.

    Returns the current (or most recent) session with the session_stats
    jsonb from orb_sessions — attempted, filled, exit counters (stopped, eod,
    emergency, target_hit), losses, gross_pnl.
    """
    scope = getattr(settings, "gate_scope", "paper")
    async with async_session_factory() as db:
        row = (
            (
                await db.execute(
                    text("""
                        SELECT id, session, frozen_at, universe_count, candidate_count,
                               session_stats, last_active_at
                        FROM orb_sessions
                        WHERE scope = :scope
                        ORDER BY session DESC LIMIT 1
                    """),
                    {"scope": scope},
                )
            )
            .mappings()
            .first()
        )

    if not row:
        return {"session": None, "as_of": _now_utc()}

    stats = row["session_stats"] or {}
    gross_pnl_usd = _stats_gross_pnl_usd(stats)

    return {
        "session_id": row["id"],
        "session_date": str(row["session"]),
        "frozen_at": row["frozen_at"].isoformat() if row["frozen_at"] else None,
        "universe_count": row["universe_count"] or 0,
        "candidate_count": row["candidate_count"] or 0,
        "stats": {
            "attempted": int(stats.get("attempted", 0) or 0),
            "filled": int(stats.get("filled", 0) or 0),
            "stopped": int(stats.get("stopped", 0) or 0),
            "target_hit": int(stats.get("target_hit", 0) or 0),
            "eod": int(stats.get("eod", 0) or 0),
            "emergency": int(stats.get("emergency", 0) or 0),
            "losses": int(stats.get("losses", 0) or 0),
            "gross_pnl_usd": gross_pnl_usd,
        },
        "as_of": _now_utc(),
    }


# ---------------------------------------------------------------------------
# GET /api/v1/live/orb/trades  — closed trades + open positions this session
# ---------------------------------------------------------------------------


def _stats_gross_pnl_usd(stats: dict[str, Any]) -> float:
    """Session gross P&L in USD from orb_sessions.session_stats.

    The worker keeps gross_pnl in cents in memory but every DB write (heartbeat, EOD)
    converts it to USD, so the persisted value is already dollars — never divide again.
    """
    return round(float(stats.get("gross_pnl", 0) or 0), 2)


def _exit_reason(sell_types: list[str] | None) -> str:
    """Exit reason of a closed position from the sell command types it has.

    Same priority as the worker's session counters (EXIT > EMERGENCY_EXIT > STOP); never
    inferred from the P&L sign — an end-of-day exit can be a winner or a loser.
    """
    from app.orb_utilities import classify_exit  # noqa: PLC0415

    return classify_exit({t: 1 for t in (sell_types or [])})


@router.get("/orb/trades", dependencies=[Depends(_require_reader), Depends(_check_rate_limit)])
async def get_orb_trades() -> dict[str, Any]:
    """Today's ORB trades: closed positions with per-trade P&L + open positions with ORB state.

    Closed positions include: entry/exit prices, realized P&L, risk multiple,
    hold duration, and exit reason (stopped / eod / emergency / target_hit / unknown)
    from the sell orders the position has.
    Open positions include: ORB state (PROTECTED/EXITING/RECOVERING), stop price.
    """
    scope = getattr(settings, "gate_scope", "paper")
    async with async_session_factory() as db:
        # Get the most recent session for today
        sess_row = (
            (
                await db.execute(
                    text("""
                        SELECT id, session, session_stats
                        FROM orb_sessions
                        WHERE scope = :scope
                        ORDER BY session DESC LIMIT 1
                    """),
                    {"scope": scope},
                )
            )
            .mappings()
            .first()
        )

        if not sess_row:
            return {"trades": [], "open_positions": [], "session_pnl_usd": 0.0,
                    "session_date": None, "as_of": _now_utc()}

        session_id = sess_row["id"]
        session_date = str(sess_row["session"])
        stats = sess_row["session_stats"] or {}
        session_pnl = _stats_gross_pnl_usd(stats)

        pos_rows = (
            (
                await db.execute(
                    text("""
                        SELECT p.symbol, p.state,
                               p.actual_quantity, p.actual_avg_entry, p.actual_stop_price,
                               p.planned_quantity, p.planned_entry_price, p.planned_stop_price,
                               p.planned_risk_usd, p.actual_risk_usd, p.realized_pnl_usd,
                               p.submitted_at, p.filled_at, p.protected_at, p.closed_at,
                               (SELECT array_agg(DISTINCT c.command_type)
                                  FROM orb_commands c
                                 WHERE c.position_id = p.id
                                   AND c.command_type IN
                                       ('STOP', 'EXIT', 'EMERGENCY_EXIT', 'TARGET')
                               ) AS sell_types
                        FROM orb_positions p
                        WHERE p.session_id = :sid
                        ORDER BY p.submitted_at ASC
                    """),
                    {"sid": session_id},
                )
            )
            .mappings()
            .all()
        )

    closed, open_pos = [], []
    for p in pos_rows:
        sym = p["symbol"]
        # actual_quantity 0 is a real value (never filled) — don't display the plan for it
        qty = int(
            p["actual_quantity"] if p["actual_quantity"] is not None
            else (p["planned_quantity"] or 0)
        )
        avg_entry = float(p["actual_avg_entry"] or p["planned_entry_price"] or 0)
        stop = float(p["actual_stop_price"] or p["planned_stop_price"] or 0)
        planned_risk = float(p["planned_risk_usd"] or 0)
        # R is measured on the risk actually taken (fill price, filled qty) when recorded.
        r_denominator = float(p["actual_risk_usd"] or 0) or planned_risk
        pnl = float(p["realized_pnl_usd"] or 0) if p["realized_pnl_usd"] is not None else None

        # Derive exit price from P&L when possible
        avg_exit = None
        if pnl is not None and qty > 0 and avg_entry > 0:
            avg_exit = round(avg_entry + pnl / qty, 4)

        # Hold duration
        hold_min = None
        if p["filled_at"] and p["closed_at"]:
            hold_min = round(
                (p["closed_at"] - p["filled_at"]).total_seconds() / 60, 1
            )

        risk_multiple = (
            round(pnl / r_denominator, 2) if pnl is not None and r_denominator > 0 else None
        )

        if p["state"] in ("CLOSED", "CANCELED", "REJECTED"):
            if p["state"] == "CLOSED":
                closed.append({
                    "symbol": sym,
                    "state": p["state"],
                    "qty": qty,
                    "avg_entry": round(avg_entry, 4),
                    "avg_exit": avg_exit,
                    "stop_price": round(stop, 4) if stop else None,
                    "realized_pnl_usd": round(pnl, 2) if pnl is not None else None,
                    "planned_risk_usd": round(planned_risk, 2),
                    "risk_multiple": risk_multiple,
                    "hold_duration_minutes": hold_min,
                    "exit_reason": _exit_reason(p.get("sell_types")),
                    "submitted_at": p["submitted_at"].isoformat() if p["submitted_at"] else None,
                    "filled_at": p["filled_at"].isoformat() if p["filled_at"] else None,
                    "closed_at": p["closed_at"].isoformat() if p["closed_at"] else None,
                })
        else:
            open_pos.append({
                "symbol": sym,
                "orb_state": p["state"],
                "qty": qty,
                "avg_entry": round(avg_entry, 4),
                "stop_price": round(stop, 4) if stop else None,
                "submitted_at": p["submitted_at"].isoformat() if p["submitted_at"] else None,
                "filled_at": p["filled_at"].isoformat() if p["filled_at"] else None,
            })

    return {
        "session_date": session_date,
        "session_pnl_usd": session_pnl,
        "trades": closed,
        "open_positions": open_pos,
        "count_closed": len(closed),
        "count_open": len(open_pos),
        "as_of": _now_utc(),
    }


# ---------------------------------------------------------------------------
# GET /api/v1/live/orb/candidates  — today's frozen candidates with intel + position state
# ---------------------------------------------------------------------------


@router.get("/orb/candidates", dependencies=[Depends(_require_reader), Depends(_check_rate_limit)])
async def get_orb_candidates() -> dict[str, Any]:
    """Today's frozen ORB candidates with OR data, intel tier, and position state.

    Joins orb_opening_ranges (OR data) with orb_decision_attribution (intel tier)
    and orb_positions (whether a position was opened and its current state).
    Returns the full candidate watchlist as the strategy sees it.
    """
    scope = getattr(settings, "gate_scope", "paper")
    async with async_session_factory() as db:
        sess_row = (
            (
                await db.execute(
                    text("""
                        SELECT id, session, frozen_at
                        FROM orb_sessions
                        WHERE scope = :scope
                        ORDER BY session DESC LIMIT 1
                    """),
                    {"scope": scope},
                )
            )
            .mappings()
            .first()
        )

        if not sess_row:
            return {"candidates": [], "count": 0, "session_date": None, "as_of": _now_utc()}

        session_id = sess_row["id"]

        # Candidates from OR data
        or_rows = (
            (
                await db.execute(
                    text("""
                        SELECT symbol, rvol_rank, rvol, is_bullish,
                               or_high, or_low, or_close, or_volume,
                               atr14, entry_limit, stop_reference
                        FROM orb_opening_ranges
                        WHERE session_id = :sid
                        ORDER BY rvol_rank ASC NULLS LAST
                    """),
                    {"sid": session_id},
                )
            )
            .mappings()
            .all()
        )

        # Intel tiers from attribution
        attr_rows = (
            (
                await db.execute(
                    text("""
                        SELECT DISTINCT ON (symbol)
                               symbol, intelligence_tier, watchlist_included
                        FROM orb_decision_attribution
                        WHERE session_id = :sid
                        ORDER BY symbol, decision_timestamp DESC
                    """),
                    {"sid": session_id},
                )
            )
            .mappings()
            .all()
        )
        intel: dict[str, dict[str, Any]] = {
            r["symbol"]: {
                "intel_tier": r["intelligence_tier"],
                "watchlist_included": r["watchlist_included"],
            }
            for r in attr_rows
        }

        # Position states
        pos_rows = (
            (
                await db.execute(
                    text("""
                        SELECT symbol, state, actual_stop_price
                        FROM orb_positions
                        WHERE session_id = :sid
                        ORDER BY created_at DESC
                    """),
                    {"sid": session_id},
                )
            )
            .mappings()
            .all()
        )
        pos_state: dict[str, dict[str, Any]] = {}
        for r in pos_rows:
            if r["symbol"] not in pos_state:
                pos_state[r["symbol"]] = {
                    "orb_state": r["state"],
                    "stop_price": float(r["actual_stop_price"]) if r["actual_stop_price"] else None,
                }

    candidates = []
    for r in or_rows:
        sym = r["symbol"]
        tier_info = intel.get(sym, {})
        pos_info = pos_state.get(sym, {})
        candidates.append({
            "symbol": sym,
            "rvol_rank": r["rvol_rank"],
            "rvol": float(r["rvol"]) if r["rvol"] else None,
            "is_bullish": bool(r["is_bullish"]),
            "or_high": float(r["or_high"]) if r["or_high"] else None,
            "or_low": float(r["or_low"]) if r["or_low"] else None,
            "or_close": float(r["or_close"]) if r["or_close"] else None,
            "or_volume": int(r["or_volume"]) if r["or_volume"] else None,
            "atr14": float(r["atr14"]) if r["atr14"] else None,
            "entry_limit": float(r["entry_limit"]) if r["entry_limit"] else None,
            "stop_reference": float(r["stop_reference"]) if r["stop_reference"] else None,
            # Intelligence gate
            "intel_tier": tier_info.get("intel_tier", "unranked"),
            "watchlist_included": tier_info.get("watchlist_included"),
            # Position state (None if no breakout occurred)
            "orb_state": pos_info.get("orb_state"),
            "stop_price": pos_info.get("stop_price"),
            "breakout_occurred": sym in pos_state,
        })

    return {
        "session_date": str(sess_row["session"]),
        "frozen_at": sess_row["frozen_at"].isoformat() if sess_row["frozen_at"] else None,
        "candidates": candidates,
        "count": len(candidates),
        "as_of": _now_utc(),
    }


# ---------------------------------------------------------------------------
# GET /api/v1/live/worker-status
# ---------------------------------------------------------------------------

_MARKET_OPEN_ET = (9, 30)  # hour, minute
_OR_END_ET = (10, 0)
_EOD_EXIT_ET = (15, 45)
_MARKET_CLOSE_ET = (16, 0)


def _et_hm(h: int, m: int, ref: datetime | None = None) -> datetime:
    """ET datetime at hour:minute on the same date as ref (or today if ref is None)."""
    base = ref if ref is not None else _now_et()
    return base.replace(hour=h, minute=m, second=0, microsecond=0)


def _phase_and_next(now_et: datetime, positions_open: int) -> tuple[str, str, int]:
    """Return (phase, next_event_name, seconds_to_next_event)."""
    t = (now_et.hour, now_et.minute)

    if t < _MARKET_OPEN_ET:
        nxt = _et_hm(*_MARKET_OPEN_ET, ref=now_et)
        return "pre_market", "market_open", max(0, int((nxt - now_et).total_seconds()))

    if t < _OR_END_ET:
        nxt = _et_hm(*_OR_END_ET, ref=now_et)
        return "or_collection", "or_complete", max(0, int((nxt - now_et).total_seconds()))

    if t < _EOD_EXIT_ET:
        nxt = _et_hm(*_EOD_EXIT_ET, ref=now_et)
        phase = "monitoring" if positions_open > 0 else "awaiting_breakout"
        return phase, "eod_liquidation", max(0, int((nxt - now_et).total_seconds()))

    if t < _MARKET_CLOSE_ET:
        nxt = _et_hm(*_MARKET_CLOSE_ET, ref=now_et)
        return "eod_liquidation", "market_close", max(0, int((nxt - now_et).total_seconds()))

    # After market close — find next actual trading day using exchange calendar.
    # +1 day is wrong on Friday evening (would show Saturday) and before holidays.
    try:
        import pandas_market_calendars as mcal  # available as pyproject.toml dependency
        cal = mcal.get_calendar("XNYS")
        start = (now_et + timedelta(days=1)).date()
        end = start + timedelta(days=7)
        schedule = cal.schedule(start_date=start, end_date=end)
        if not schedule.empty:
            next_open_utc = schedule.iloc[0]["market_open"].to_pydatetime()
            next_open = next_open_utc.astimezone(_ET)
        else:
            raise ValueError("empty schedule")
    except Exception as exc:  # noqa: BLE001 — optional calendar lib; weekday fallback below
        logger.debug("next_open_calendar_fallback", err=str(exc)[:200])
        # Fallback: skip weekends (doesn't handle holidays but beats +1 day)
        nxt = now_et + timedelta(days=1)
        while nxt.weekday() >= 5:
            nxt += timedelta(days=1)
        next_open = nxt.replace(
            hour=_MARKET_OPEN_ET[0], minute=_MARKET_OPEN_ET[1], second=0, microsecond=0
        )
    return (
        "session_closed",
        "next_session_open",
        max(0, int((next_open - now_et).total_seconds())),
    )


@router.get("/worker-status", dependencies=[Depends(_require_reader), Depends(_check_rate_limit)])
async def get_worker_status() -> dict[str, Any]:
    """Current orb-worker phase, session info, and countdown to next scheduled event."""
    scope = getattr(settings, "gate_scope", "paper")
    today = date.today()

    session_id = None
    session_date = None
    candidate_count = 0
    positions_open = 0
    positions_total = 0

    last_active_at = None
    worker_alive = False

    async with async_session_factory() as db:
        # Current session — include heartbeat for true worker liveness
        sess = (
            (
                await db.execute(
                    text("""SELECT id, session, candidate_count, last_active_at, session_stats
                    FROM orb_sessions
                    WHERE scope = :scope
                    ORDER BY session DESC LIMIT 1"""),
                    {"scope": scope},
                )
            )
            .mappings()
            .first()
        )
        if sess:
            session_id = sess["id"]
            session_date = str(sess["session"])
            candidate_count = int(sess["candidate_count"] or 0)
            last_active_at = sess.get("last_active_at")
            # Worker is alive if heartbeat is within the last 90s
            if last_active_at:
                age_s = (datetime.now(UTC) - last_active_at.astimezone(UTC)).total_seconds()
                worker_alive = age_s < 90

        # Open position counts for today
        if session_id:
            cnt = (
                (
                    await db.execute(
                        text("""SELECT
                           COUNT(*) FILTER (
                               WHERE state NOT IN ('CLOSED','CANCELED','REJECTED')
                           ) AS open_cnt,
                           COUNT(*) AS total_cnt
                        FROM orb_positions WHERE session_id = :sid"""),
                        {"sid": session_id},
                    )
                )
                .mappings()
                .first()
            )
            if cnt:
                positions_open = int(cnt["open_cnt"] or 0)
                positions_total = int(cnt["total_cnt"] or 0)

    now_et = _now_et()
    is_today = session_date == str(today)
    phase, next_event, secs_to_next = _phase_and_next(now_et, positions_open)

    # If session is from a prior day, the worker is sleeping/pre-market
    if not is_today and now_et.hour < 16:
        phase = "pre_market"
        next_event = "market_open"
        secs_to_next = max(0, int((_et_hm(*_MARKET_OPEN_ET) - now_et).total_seconds()))

    next_event_at = (datetime.now(UTC) + timedelta(seconds=secs_to_next)).isoformat()

    # Session stats from orb_sessions.session_stats jsonb
    raw_stats: dict[str, Any] = {}
    if sess and sess.get("session_stats"):
        raw_stats = sess["session_stats"]
    gross_pnl_usd = _stats_gross_pnl_usd(raw_stats)

    return {
        "phase": phase,
        "session_date": session_date,
        "session_id": session_id,
        "candidate_count": candidate_count,
        "positions_open": positions_open,
        "positions_total": positions_total,
        "market_open": _MARKET_OPEN_ET <= (now_et.hour, now_et.minute) < _MARKET_CLOSE_ET,
        "worker_alive": worker_alive,  # True only if heartbeat < 90s old
        "last_active_at": last_active_at.isoformat() if last_active_at else None,
        "next_event": next_event,
        "next_event_in_seconds": secs_to_next,
        "next_event_at": next_event_at,
        # Session-level trading stats (populated by orb_worker at EOD and on fills)
        "session_pnl_usd": gross_pnl_usd,
        "session_stats": {
            "attempted": int(raw_stats.get("attempted", 0) or 0),
            "filled": int(raw_stats.get("filled", 0) or 0),
            "stopped": int(raw_stats.get("stopped", 0) or 0),
            "target_hit": int(raw_stats.get("target_hit", 0) or 0),
            "eod": int(raw_stats.get("eod", 0) or 0),
            "emergency": int(raw_stats.get("emergency", 0) or 0),
            "losses": int(raw_stats.get("losses", 0) or 0),
            "rejected": int(raw_stats.get("rejected", 0) or 0),
        },
        "regime": {
            "spy_below_sma200": bool(raw_stats.get("spy_below_sma200")),
            "vix_stress": bool(raw_stats.get("vix_stress")),
            "macro_blackout": raw_stats.get("macro_blackout"),
        },
        "as_of": _now_utc(),
    }


# ---------------------------------------------------------------------------
# GET /api/v1/live/stream — Server-Sent Events push channel
# ---------------------------------------------------------------------------


async def _sse_event(data: dict[str, Any], event: str = "update") -> str:
    """Format a dict as an SSE frame."""
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


async def _stream_live_data(
    request: Request,
    interval_seconds: int,
) -> AsyncGenerator[str, None]:
    """Generator that pushes account + positions + worker-status every interval_seconds.

    Yields SSE frames. Stops when the client disconnects (request.is_disconnected).
    Each frame is a JSON object with keys: account, positions, worker_status, as_of.
    """
    headers = _alpaca_headers()
    base = _base()

    while True:
        if await request.is_disconnected():
            break

        try:
            async with httpx.AsyncClient(timeout=4) as c:
                acct_r, pos_r = await asyncio.gather(
                    c.get(f"{base}/v2/account", headers=headers),
                    c.get(f"{base}/v2/positions", headers=headers),
                )

            account_data: dict[str, Any] = {}
            if acct_r.status_code == 200:
                a = acct_r.json()
                equity = float(a.get("equity") or 0)
                last_eq = float(a.get("last_equity") or equity)
                account_data = {
                    "equity": round(equity, 2),
                    "cash": round(float(a.get("cash") or 0), 2),
                    "day_pnl": round(equity - last_eq, 2),
                    "buying_power": round(float(a.get("buying_power") or 0), 2),
                }

            positions_data: list[dict[str, Any]] = []
            if pos_r.status_code == 200 and isinstance(pos_r.json(), list):
                for p in pos_r.json():
                    positions_data.append(
                        {
                            "symbol": p.get("symbol"),
                            "qty": int(float(p.get("qty") or 0)),
                            "current_price": round(float(p.get("current_price") or 0), 4),
                            "unrealized_pnl": round(float(p.get("unrealized_pl") or 0), 2),
                            "unrealized_pnl_pct": round(
                                float(p.get("unrealized_plpc") or 0) * 100, 3
                            ),
                        }
                    )

            payload = {
                "account": account_data,
                "positions": positions_data,
                "positions_count": len(positions_data),
                "total_unrealized_pnl": round(sum(p["unrealized_pnl"] for p in positions_data), 2),
                "as_of": _now_utc(),
            }
            yield await _sse_event(payload)

        except Exception as exc:
            logger.warning("sse_stream_error err=%s", str(exc)[:200], exc_info=True)
            yield await _sse_event({"error": "upstream_error"}, event="error")

        await asyncio.sleep(interval_seconds)

    yield await _sse_event({}, event="close")


@router.get(
    "/stream",
    dependencies=[Depends(_require_reader)],
    response_class=StreamingResponse,
    include_in_schema=True,
)
async def live_stream(
    request: Request,
    interval: int = 5,
) -> StreamingResponse:
    """Server-Sent Events stream — pushes account + positions every `interval` seconds.

    Connect once; the server pushes updates without the client polling.
    Each event is JSON with keys: account, positions, positions_count,
    total_unrealized_pnl, as_of.

    Recommended interval: 5s for positions table, 10s for account header.
    Max interval: 30s. Min interval: 2s (rate-limited below that).

    Usage:
        const es = new EventSource('/api/v1/live/stream?interval=5', {
            headers: { 'X-API-Key': apiKey }
        });
        es.addEventListener('update', e => render(JSON.parse(e.data)));
        es.addEventListener('error', e => console.error(e));
    """
    interval = max(2, min(30, interval))  # clamp to [2, 30]
    return StreamingResponse(
        _stream_live_data(request, interval),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # disable nginx buffering
            "Connection": "keep-alive",
        },
    )
