"""Read-only intelligence export API for the alt-agi intelligence engine.

Authentication: X-API-Key or Authorization: Bearer header with AGENT_API_KEY.
Database role: alt_paper_reader (read-only).
No order placement, modification or cancellation.

Correct column names (from migration 0066):
  orb_opening_ranges: atr14 (not atr_14), is_bullish (not static_eligible)
  Frozen candidates: WHERE finalized_at IS NOT NULL
"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import async_session_factory
from app.services.orb_snapshot import (
    candidate_content_digest as _canon_digest,
)
from app.services.orb_snapshot import (
    candidate_snap_id as _canon_snap_id,
)

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/api/v1/intelligence-export", tags=["intelligence-export"])

_bearer = HTTPBearer(auto_error=False)


def _require_reader(
    key: str | None = Header(None, alias="X-API-Key"),
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> None:
    """Verify AGENT_API_KEY. Rejects missing or invalid credentials."""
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


def _now_utc() -> str:
    return datetime.now(UTC).isoformat()


def _snap_id(*parts: str) -> str:
    """Canonical SHA-256 snapshot ID from immutable source content."""
    payload = json.dumps(list(parts), separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def _context(row: Any, source_type: str = "PAPER_ACTUAL") -> dict[str, Any]:
    """Build canonical StrategyContext. Uses ALTOGUARDA_PAPER_ACCOUNT_ID, not scope string.

    strategy_id comes from the session row's strategy_version field (e.g. "ALT-ORB-01.1.0.0")
    with just the strategy name extracted, or from ALTOGUARDA_PAPER_STRATEGY config.
    This supports alt-agi's generalized multi-strategy framework — no longer hardcoded.
    """
    account_ref = getattr(settings, "ALTOGUARDA_PAPER_ACCOUNT_ID", "") or str(
        getattr(row, "scope", "")
    )
    # Derive strategy_id from the session row's strategy_version ("ALT-ORB-01.1.0.0" → "ALT-ORB-01")
    # or from ALTOGUARDA_PAPER_STRATEGY env var, with fallback for backward compat.
    row_strategy_version = str(getattr(row, "strategy_version", "") or "")
    if row_strategy_version and "." in row_strategy_version:
        # "ALT-ORB-01.1.0.0" → "ALT-ORB-01"
        strategy_id = row_strategy_version.rsplit(".", 3)[0]
    else:
        strategy_id = str(getattr(settings, "ALTOGUARDA_PAPER_STRATEGY", "")) or "ALT-ORB-01"
    return {
        "installation_id": str(getattr(settings, "INSTALLATION_ID", "")),
        "environment": str(getattr(settings, "ENVIRONMENT", "paper")),
        "account_ref": account_ref,
        "strategy_id": strategy_id,
        "strategy_version": row_strategy_version,
        "config_digest": str(getattr(row, "config_digest", "") or ""),
        "session_id": str(getattr(row, "id", "")),
        "session_date": str(getattr(row, "session", "")),
        "data_feed": str(getattr(row, "feed", "") or "iex"),
        "source_type": source_type,
    }


async def _db_session() -> AsyncGenerator[AsyncSession, None]:
    async with async_session_factory() as db:
        yield db


@router.get("/capabilities", dependencies=[Depends(_require_reader)])
async def capabilities(db: AsyncSession = Depends(_db_session)) -> dict[str, Any]:
    """Available observation types. Includes deployment provenance verification."""
    installation = str(getattr(settings, "INSTALLATION_ID", ""))
    environment = str(getattr(settings, "ENVIRONMENT", "paper"))
    account_id = str(getattr(settings, "ALTOGUARDA_PAPER_ACCOUNT_ID", ""))
    db_host = str(getattr(settings, "POSTGRES_HOST", ""))

    # Verify this is a production deployment, not a test database
    # Reject known test installation IDs
    test_installations = {"test-installation", "test", "fixture", ""}
    is_test_deployment = installation in test_installations or environment == "test"

    # Verify actual DB has real sessions
    real_sessions = 0
    try:
        result = await db.execute(text("SELECT COUNT(*) FROM orb_sessions WHERE scope IS NOT NULL"))
        real_sessions = result.scalar() or 0
    except SQLAlchemyError as exc:
        logger.warning("capabilities_session_count_failed", err=str(exc)[:200])

    return {
        "schema_version": "v1",
        "strategy_id": str(getattr(settings, "ALTOGUARDA_PAPER_STRATEGY", "")) or "ALT-ORB-01",
        "installation_id": installation,
        "environment": environment,
        "account_ref": account_id,
        "database_host": db_host,
        "is_production_deployment": not is_test_deployment,
        "real_session_count": real_sessions,
        "available_snapshot_types": [
            {"type": "SESSION", "status": "available"},
            {"type": "CANDIDATES", "status": "available", "note": "Only after candidate freeze"},
            {
                "type": "EXECUTIONS",
                "status": "partial",
                "note": "Positions and orders; costs unavailable",
            },
            {"type": "PERFORMANCE", "status": "partial", "note": "Gross P&L only; costs unknown"},
            {
                "type": "PORTFOLIO",
                "status": "not_implemented",
                "note": "Account equity requires Alpaca API; not in this release",
            },
            {
                "type": "MARKET",
                "status": "not_available",
                "note": "Use Alpaca market data APIs directly",
            },
            {
                "type": "DECISION",
                "status": "partial",
                "note": "Available after attribution migration 0067; lever_effects after 0079",
            },
            {
                "type": "TRADE_OUTCOME",
                "status": "partial",
                "note": "Available after attribution migration 0067",
            },
        ],
        "limitations": [
            "Account equity and cash require Alpaca API — not stored in PostgreSQL",
            (
                "Source type: QUARANTINED — test deployment, not production"
                if is_test_deployment
                else "Source type: PAPER_ACTUAL"
            ),
            "Order cost/commission data unavailable from read-only interface",
            "orb_commands are order intents, not confirmed broker fills",
        ],
        "provenance_warning": (
            "TEST_DEPLOYMENT: installation_id is not a production installation. "
            "Data from this exporter must be classified as SYNTHETIC_FIXTURE, not PAPER_ACTUAL."
            if is_test_deployment
            else None
        ),
    }


def _session_phase(row: Any) -> str:
    """Derive the current strategy lifecycle phase from DB state alone.

    PRE_SESSION      — no session row for today yet (worker sleeping)
    UNIVERSE_BUILDING — session created but OR window not yet frozen
                        (covers 8:30 AM wake → 9:35 AM freeze)
    ENTRY_WINDOW      — OR frozen, session stats not yet written
                        (covers 9:35 AM candidates frozen → 4:05 PM session end)
    SESSION_COMPLETE  — session_stats written at session end
    """
    if row is None:
        return "PRE_SESSION"
    if row.frozen_at is None:
        return "UNIVERSE_BUILDING"
    if getattr(row, "session_stats", None) is None:
        return "ENTRY_WINDOW"
    return "SESSION_COMPLETE"


@router.get("/sessions", dependencies=[Depends(_require_reader)])
async def list_sessions(
    limit: int = Query(30, ge=1, le=90),
    db: AsyncSession = Depends(_db_session),
) -> dict[str, Any]:
    """List past sessions ordered by date descending — use for a date picker.

    Returns up to `limit` sessions with key metadata. Each row has session_date,
    session_id, phase, frozen_at, candidate_count, and session_stats (if complete).
    """
    rows = (
        await db.execute(
            text("""
            SELECT id, session, frozen_at, universe_count, candidate_count,
                   session_stats, scope
            FROM orb_sessions
            ORDER BY session DESC, created_at DESC
            LIMIT :lim
        """),
            {"lim": limit},
        )
    ).fetchall()

    return {
        "sessions": [
            {
                "session_id": str(r.id),
                "session_date": str(r.session),
                "phase": _session_phase(r),
                "frozen_at": r.frozen_at.isoformat() if r.frozen_at else None,
                "universe_count": r.universe_count,
                "candidate_count": r.candidate_count,
                "session_stats": r.session_stats,
            }
            for r in rows
        ],
        "count": len(rows),
    }


@router.get("/sessions/current", dependencies=[Depends(_require_reader)])
async def current_session(db: AsyncSession = Depends(_db_session)) -> dict[str, Any]:
    """Return the most recent ORB session with lifecycle phase and session stats."""
    result = await db.execute(
        text("""
            SELECT id, session, strategy_version, config_digest, feed, scope,
                   frozen_at, universe_count, candidate_count, session_stats
            FROM orb_sessions
            ORDER BY session DESC, created_at DESC
            LIMIT 1
        """)
    )
    row = result.fetchone()
    if row is None:
        return {"session": None, "phase": "PRE_SESSION", "limitations": ["No sessions found"]}

    obs_at = row.frozen_at.isoformat() if row.frozen_at else _now_utc()
    snap_id = _snap_id("SESSION", str(row.id), str(row.session), str(row.config_digest))
    return {
        "snapshot_id": snap_id,
        "snapshot_type": "SESSION",
        "context": _context(row),
        "source_ref": f"orb_sessions/{row.id}",
        "content_digest": snap_id,
        "observed_at": obs_at,
        "available_at": obs_at,
        "quality": "COMPLETE" if row.frozen_at else "PARTIAL",
        "payload": {
            "session_id": str(row.id),
            "session_date": str(row.session),
            "phase": _session_phase(row),
            "strategy_version": str(row.strategy_version or ""),
            "config_digest": str(row.config_digest or ""),
            "feed": str(row.feed or "iex"),
            "scope": str(row.scope or ""),
            "frozen_at": row.frozen_at.isoformat() if row.frozen_at else None,
            "universe_count": row.universe_count,
            "candidate_count": row.candidate_count,
            "session_stats": row.session_stats,
        },
        "limitations": ["Session not yet frozen — candidates unavailable"]
        if not row.frozen_at
        else [],
    }


def _session_universe_source(session_stats: Any) -> str:
    """orb_sessions.session_stats['universe_source'], default "premarket"."""
    stats = session_stats
    if isinstance(stats, str):
        try:
            stats = json.loads(stats)
        except ValueError:
            stats = None
    src = stats.get("universe_source") if isinstance(stats, dict) else None
    return src if isinstance(src, str) and src else "premarket"


@router.get("/universe", dependencies=[Depends(_require_reader)])
async def universe_snapshot(
    session_id: str = Query(..., description="ORB session ID"),
    db: AsyncSession = Depends(_db_session),
) -> dict[str, Any]:
    """Full premarket universe for a session — all symbols considered, with source.

    Returns every symbol that was included in the universe before OR collection
    (not just the top-20 candidates that were frozen). Includes:
      source=scan          — from TradingView gap scan (best quality, real catalyst)
      source=adv_fallback  — from ADV top-30 when scan unavailable
      source=etf_floor     — SPY or QQQ added as guaranteed daily floor
      source=full_universe_rvol — selected at 09:35 by the full-universe RVOL ranking
                           (payload.universe_source="full_universe_rvol" for the session)

    Use this to show the full pipeline: 200 TV candidates → 15-30 universe
    symbols → N frozen candidates → M breakout signals.
    """
    sess_q = await db.execute(
        text(
            "SELECT id, session, strategy_version, config_digest, feed, scope, frozen_at, "
            "session_stats "
            "FROM orb_sessions WHERE id=:sid"
        ),
        {"sid": session_id},
    )
    sess = sess_q.fetchone()
    if sess is None:
        raise HTTPException(404, f"Session {session_id!r} not found")

    rows = (
        await db.execute(
            text("""
            SELECT symbol, asset_id, atr14, adv20, prior_close, rank,
                   COALESCE(source, 'scan') AS source, created_at
            FROM orb_universe
            WHERE session_id = :sid
            ORDER BY rank
        """),
            {"sid": session_id},
        )
    ).fetchall()

    symbols = [
        {
            "symbol": r.symbol,
            "asset_id": r.asset_id,
            "atr14": str(r.atr14) if r.atr14 else None,
            "adv20": str(r.adv20) if r.adv20 else None,
            "prior_close": str(r.prior_close) if r.prior_close else None,
            "rank": r.rank,
            "source": r.source,
            "added_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]

    obs_at = datetime.now(UTC).isoformat()
    snap_id = _snap_id("UNIVERSE", session_id, obs_at)
    return {
        "snapshot_id": snap_id,
        "snapshot_type": "UNIVERSE",
        "context": _context(sess, "PAPER_ACTUAL"),
        "source_ref": f"orb_sessions/{session_id}/universe",
        "content_digest": snap_id,
        "observed_at": obs_at,
        "available_at": obs_at,
        "quality": "COMPLETE",
        "payload": {
            "symbols": symbols,
            "total": len(symbols),
            # "full_universe_rvol" when the 09:35 full-universe selection replaced the
            # premarket universe; its symbols then carry source=full_universe_rvol.
            "universe_source": _session_universe_source(getattr(sess, "session_stats", None)),
            "by_source": {
                "scan": sum(1 for s in symbols if s["source"] == "scan"),
                "adv_fallback": sum(1 for s in symbols if s["source"] == "adv_fallback"),
                "etf_floor": sum(1 for s in symbols if s["source"] == "etf_floor"),
                "full_universe_rvol": sum(
                    1 for s in symbols if s["source"] == "full_universe_rvol"
                ),
            },
        },
        "limitations": [],
    }


@router.get("/snapshots", dependencies=[Depends(_require_reader)])
async def list_snapshots(
    snapshot_type: str | None = Query(None),
    session_date: str | None = Query(None),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(_db_session),
) -> dict[str, Any]:
    """List available snapshots (lightweight). Retrieve full payload via /snapshots/{id}."""
    # asyncpg cannot infer type for NULL parameters; build query conditionally
    if session_date:
        rows_q = await db.execute(
            text("""
                SELECT id, session, strategy_version, config_digest, feed, scope,
                       frozen_at, universe_count, candidate_count
                FROM orb_sessions
                WHERE session::text = :session_date
                ORDER BY session DESC, created_at DESC
                LIMIT :limit OFFSET :offset
            """),
            {"session_date": session_date, "limit": limit, "offset": offset},
        )
    else:
        rows_q = await db.execute(
            text("""
                SELECT id, session, strategy_version, config_digest, feed, scope,
                       frozen_at, universe_count, candidate_count
                FROM orb_sessions
                ORDER BY session DESC, created_at DESC
                LIMIT :limit OFFSET :offset
            """),
            {"limit": limit, "offset": offset},
        )
    sessions = rows_q.fetchall()
    items = []
    for row in sessions:
        if snapshot_type is None or snapshot_type == "SESSION":
            obs_at = row.frozen_at.isoformat() if row.frozen_at else _now_utc()
            snap_id = _snap_id("SESSION", str(row.id), str(row.session), str(row.config_digest))
            items.append(
                {
                    "snapshot_id": snap_id,
                    "snapshot_type": "SESSION",
                    "session_date": str(row.session),
                    "quality": "COMPLETE" if row.frozen_at else "PARTIAL",
                    "observed_at": obs_at,
                    "source_ref": f"orb_sessions/{row.id}",
                }
            )
        if (snapshot_type is None or snapshot_type == "CANDIDATES") and row.frozen_at:
            snap_id = _canon_snap_id(str(row.id), row.frozen_at, str(row.config_digest))
            items.append(
                {
                    "snapshot_id": snap_id,
                    "snapshot_type": "CANDIDATES",
                    "session_date": str(row.session),
                    "quality": "COMPLETE",
                    "observed_at": row.frozen_at.isoformat(),
                    "source_ref": f"orb_sessions/{row.id}/candidates",
                }
            )
    return {"items": items, "count": len(items), "limit": limit, "offset": offset}


@router.get("/snapshots/{snapshot_id}", dependencies=[Depends(_require_reader)])
async def get_snapshot(snapshot_id: str, db: AsyncSession = Depends(_db_session)) -> dict[str, Any]:
    """Retrieve full canonical snapshot payload by deterministic ID."""
    rows_q = await db.execute(
        text("""
            SELECT id, session, strategy_version, config_digest, feed, scope,
                   frozen_at, universe_count, candidate_count
            FROM orb_sessions
            ORDER BY session DESC
            LIMIT 100
        """)
    )
    for row in rows_q.fetchall():
        obs_at = row.frozen_at.isoformat() if row.frozen_at else _now_utc()

        sess_snap_id = _snap_id("SESSION", str(row.id), str(row.session), str(row.config_digest))
        if sess_snap_id == snapshot_id:
            return {
                "snapshot_id": snapshot_id,
                "snapshot_type": "SESSION",
                "context": _context(row),
                "source_ref": f"orb_sessions/{row.id}",
                "content_digest": snapshot_id,
                "observed_at": obs_at,
                "available_at": obs_at,
                "quality": "COMPLETE" if row.frozen_at else "PARTIAL",
                "payload": {
                    "session_id": str(row.id),
                    "session_date": str(row.session),
                    "strategy_version": str(row.strategy_version or ""),
                    "config_digest": str(row.config_digest or ""),
                    "feed": str(row.feed or "iex"),
                    "scope": str(row.scope or ""),
                    "frozen_at": row.frozen_at.isoformat() if row.frozen_at else None,
                    "universe_count": row.universe_count,
                    "candidate_count": row.candidate_count,
                },
                "limitations": ["Session not yet frozen"] if not row.frozen_at else [],
            }

        if row.frozen_at:
            cand_snap_id = _canon_snap_id(str(row.id), row.frozen_at, str(row.config_digest))
            if cand_snap_id == snapshot_id:
                # Correct SQL: atr14 (not atr_14), finalized_at IS NOT NULL (not static_eligible)
                cands_q = await db.execute(
                    text("""
                        SELECT symbol, rvol_rank, or_open, or_high, or_low, or_close,
                               or_volume, rvol, atr14, is_bullish,
                               entry_limit, stop_reference, finalized_at
                        FROM orb_opening_ranges
                        WHERE session_id = :sid AND finalized_at IS NOT NULL
                        ORDER BY rvol_rank NULLS LAST
                    """),
                    {"sid": str(row.id)},
                )
                candidates = []
                for c in cands_q.fetchall():
                    cand_digest = _snap_id(
                        "CAND",
                        c.symbol,
                        str(row.id),
                        c.finalized_at.isoformat() if c.finalized_at else "",
                    )
                    candidates.append(
                        {
                            "symbol": c.symbol,
                            "baseline_rank": c.rvol_rank,
                            "or_open": str(c.or_open),
                            "or_high": str(c.or_high),
                            "or_low": str(c.or_low),
                            "or_close": str(c.or_close),
                            "or_volume": c.or_volume,
                            "relative_volume": str(c.rvol),
                            "atr": str(c.atr14),
                            "is_bullish": bool(c.is_bullish),
                            "static_eligible": True,  # all finalized rows are the frozen set
                            "freeze_timestamp": (
                                c.finalized_at.isoformat()
                                if c.finalized_at
                                else row.frozen_at.isoformat()
                            ),
                            "strategy_version": str(row.strategy_version or ""),
                            "candidate_digest": cand_digest,
                        }
                    )
                # Use shared canonical digest (same function as orb_worker uses)
                payload_digest = _canon_digest(candidates, str(row.id), str(row.config_digest))
                return {
                    "snapshot_id": snapshot_id,
                    "snapshot_type": "CANDIDATES",
                    "context": _context(row, "PAPER_ACTUAL"),
                    "source_ref": f"orb_sessions/{row.id}/candidates",
                    "content_digest": payload_digest,
                    "observed_at": row.frozen_at.isoformat(),
                    "available_at": row.frozen_at.isoformat(),
                    # zero candidates = complete empty observation, not missing
                    "quality": "COMPLETE",
                    "payload": {
                        "session_date": str(row.session),
                        "freeze_timestamp": row.frozen_at.isoformat(),
                        "candidates": candidates,
                        "candidate_count": len(candidates),
                        "content_digest": payload_digest,
                    },
                    "limitations": ["PAPER_ACTUAL — actual execution, not bar-modeled replay"],
                }

    raise HTTPException(status_code=404, detail=f"Snapshot {snapshot_id!r} not found")


# ── Additional observation exports ────────────────────────────────────────────


@router.get("/executions", dependencies=[Depends(_require_reader)])
async def executions_snapshot(
    session_id: str = Query(..., description="ORB session ID"),
    db: AsyncSession = Depends(_db_session),
) -> dict[str, Any]:
    """Export EXECUTIONS snapshot for a session. Uses orb_commands and orb_positions."""
    # Get session context
    sess_q = await db.execute(
        text(
            "SELECT id, session, strategy_version, config_digest, feed, scope, frozen_at"
            " FROM orb_sessions WHERE id=:sid"
        ),
        {"sid": session_id},
    )
    sess = sess_q.fetchone()
    if sess is None:
        raise HTTPException(404, f"Session {session_id!r} not found")

    # Get positions with full lifecycle timestamps, stop price, and order commands
    pos_q = await db.execute(
        text("""
            SELECT p.id, p.symbol, p.state, p.actual_quantity, p.actual_avg_entry,
                   p.actual_stop_price, p.actual_risk_usd, p.broker_order_id,
                   p.submitted_at, p.filled_at, p.protected_at, p.closed_at,
                   p.realized_pnl_usd, p.planned_quantity, p.planned_entry_price,
                   p.planned_stop_price,
                   -- Aggregate stop/target orders as JSONB
                   (SELECT json_agg(json_build_object(
                       'type', c.command_type,
                       'payload', c.payload,
                       'terminal_state', c.terminal_state,
                       'submitted_at', c.submitted_at
                   ) ORDER BY c.submitted_at)
                    FROM orb_commands c
                    WHERE c.position_id = p.id
                      AND c.command_type IN ('STOP','TARGET','EXIT')
                   ) AS protection_orders
            FROM orb_positions p
            WHERE p.session_id = :sid
            ORDER BY p.submitted_at NULLS LAST
        """),
        {"sid": session_id},
    )
    positions = pos_q.fetchall()

    orders = []
    for p in positions:
        orders.append(
            {
                "order_id": str(p.id),
                "client_order_id": p.broker_order_id,
                "symbol": p.symbol,
                "side": "buy",
                "status": p.state,
                "requested_qty": str(p.planned_quantity) if p.planned_quantity else None,
                "filled_qty": str(p.actual_quantity) if p.actual_quantity else "0",
                "fill_price": str(p.actual_avg_entry) if p.actual_avg_entry else None,
                "stop_price": str(p.actual_stop_price)
                if p.actual_stop_price
                else str(p.planned_stop_price)
                if p.planned_stop_price
                else None,
                "submitted_at": p.submitted_at.isoformat() if p.submitted_at else None,
                "filled_at": p.filled_at.isoformat() if p.filled_at else None,
                "protected_at": p.protected_at.isoformat() if p.protected_at else None,
                "closed_at": p.closed_at.isoformat() if p.closed_at else None,
                "protection_orders": p.protection_orders or [],
                "cost_estimate": None,  # broker costs unavailable from this interface
            }
        )

    obs_at = datetime.now(UTC).isoformat()
    snap_id = _snap_id("EXECUTIONS", session_id, obs_at)
    return {
        "snapshot_id": snap_id,
        "snapshot_type": "EXECUTIONS",
        "context": _context(sess, "PAPER_ACTUAL"),
        "source_ref": f"orb_sessions/{session_id}/executions",
        "content_digest": snap_id,
        "observed_at": obs_at,
        "available_at": obs_at,
        "quality": "PARTIAL",  # costs unavailable
        "payload": {
            "orders": orders,
            "completeness": "PARTIAL",
        },
        "limitations": [
            "orb_commands are order intents, not confirmed broker fills",
            "Commission and cost data unavailable from read-only interface",
            "Partial fills may not be fully captured in state transitions",
        ],
    }


@router.get("/performance", dependencies=[Depends(_require_reader)])
async def performance_snapshot(
    session_id: str = Query(..., description="ORB session ID"),
    db: AsyncSession = Depends(_db_session),
) -> dict[str, Any]:
    """Export PERFORMANCE snapshot. Gross P&L from closed positions only."""
    sess_q = await db.execute(
        text(
            "SELECT id, session, strategy_version, config_digest, feed, scope, frozen_at"
            " FROM orb_sessions WHERE id=:sid"
        ),
        {"sid": session_id},
    )
    sess = sess_q.fetchone()
    if sess is None:
        raise HTTPException(404, f"Session {session_id!r} not found")

    # Closed positions with realized P&L
    closed_q = await db.execute(
        text("""
            SELECT id, symbol, actual_quantity, actual_avg_entry,
                   realized_pnl_usd, filled_at, closed_at
            FROM orb_positions
            WHERE session_id = :sid AND closed_at IS NOT NULL
            ORDER BY closed_at
        """),
        {"sid": session_id},
    )
    closed = closed_q.fetchall()

    trades = []
    gross_total = Decimal("0")
    for p in closed:
        pnl = Decimal(str(p.realized_pnl_usd)) if p.realized_pnl_usd is not None else Decimal("0")
        gross_total += pnl
        entry = Decimal(str(p.actual_avg_entry)) if p.actual_avg_entry else None
        qty = int(p.actual_quantity) if p.actual_quantity else 0

        # Derive exit price from: pnl = (exit - entry) * qty → exit = entry + pnl/qty
        # This is an exact derivation from stored gross P&L — no approximation.
        # alt-agi uses exit_price to compute return series for Sortino/Calmar analytics.
        exit_price = None
        if entry and qty > 0:
            exit_price = str((entry + pnl / Decimal(qty)).quantize(Decimal("0.0001")))

        trades.append(
            {
                "trade_id": str(p.id),
                "symbol": p.symbol,
                "entry_price": str(entry) if entry else None,
                "exit_price": exit_price,  # derived: entry + realized_pnl / qty
                "quantity": str(qty),
                "gross_pnl": str(pnl),
                "net_pnl": None,  # costs unknown
                "costs_known": False,
                "entry_time": p.filled_at.isoformat() if p.filled_at else None,
                "exit_time": p.closed_at.isoformat() if p.closed_at else None,
            }
        )

    obs_at = datetime.now(UTC).isoformat()
    snap_id = _snap_id("PERFORMANCE", session_id, obs_at)
    return {
        "snapshot_id": snap_id,
        "snapshot_type": "PERFORMANCE",
        "context": _context(sess, "PAPER_ACTUAL"),
        "source_ref": f"orb_sessions/{session_id}/performance",
        "content_digest": snap_id,
        "observed_at": obs_at,
        "available_at": obs_at,
        "quality": "PARTIAL",
        "payload": {
            "closed_trades": trades,
            "realized_gross_pnl": str(gross_total),
            "realized_net_pnl": None,  # costs unknown
            "unrealized_pnl": None,
            "equity_start": None,
            "equity_end": None,
            "deposits": "0",
            "withdrawals": "0",
            "source_type": "PAPER_ACTUAL",
            "completeness": "PARTIAL",
        },
        "limitations": [
            "Net P&L unavailable — broker commission data not stored",
            "Account equity requires Alpaca API — not in PostgreSQL",
        ],
    }


def _lever_effects(raw: Any) -> list[dict[str, Any]]:
    """orb_decision_attribution.lever_effects as a list (asyncpg may return JSON text)."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    return [e for e in raw if isinstance(e, dict)] if isinstance(raw, list) else []


@router.get("/decisions", dependencies=[Depends(_require_reader)])
async def decision_attribution_snapshot(
    session_id: str = Query(..., description="ORB session ID"),
    db: AsyncSession = Depends(_db_session),
) -> dict[str, Any]:
    """Export DECISION snapshot from orb_decision_attribution.

    Available after migration 0067 and shadow worker deployment.
    """
    # Check if attribution table exists
    try:
        await db.execute(text("SELECT COUNT(*) FROM orb_decision_attribution LIMIT 0"))
    except SQLAlchemyError as exc:
        logger.info("decision_attribution_table_unavailable", err=str(exc)[:200])
        return {
            "snapshot_type": "DECISION",
            "quality": "UNAVAILABLE",
            "limitations": ["orb_decision_attribution table not yet created — run migration 0067"],
            "payload": {"decisions": [], "completeness": "UNAVAILABLE"},
        }

    sess_q = await db.execute(
        text(
            "SELECT id, session, strategy_version, config_digest, feed, scope, frozen_at"
            " FROM orb_sessions WHERE id=:sid"
        ),
        {"sid": session_id},
    )
    sess = sess_q.fetchone()
    if sess is None:
        raise HTTPException(404, f"Session {session_id!r} not found")

    # 0079 lever_effects: probed via the catalog (not try/except) so a missing column
    # never aborts the transaction the queries below run in.
    try:
        has_lever_effects = bool(
            (
                await db.execute(
                    text(
                        "SELECT 1 FROM information_schema.columns"
                        " WHERE table_name = 'orb_decision_attribution'"
                        " AND column_name = 'lever_effects'"
                    )
                )
            ).scalar()
        )
    except SQLAlchemyError as exc:
        logger.info("decision_lever_effects_probe_failed", err=str(exc)[:200])
        has_lever_effects = False
    lever_col = ", d.lever_effects" if has_lever_effects else ""

    # Include 0068 columns (intelligence_tier, watchlist_included) with graceful fallback
    # if the migration hasn't been applied yet on this deployment.
    try:
        # savepoint: on Postgres a failed statement aborts the whole transaction, so the
        # pre-0068 fallback below could not run on the same session without it
        async with db.begin_nested():
            attr_q = await db.execute(
                text("""
                    SELECT d.id, d.signal_id, d.symbol, d.candidate_snapshot_id,
                           d.intelligence_ids_considered, d.intelligence_receipt_time,
                           d.decision_timestamp, d.policy_id, d.policy_version,
                           d.baseline_quantity, d.shadow_quantity, d.actual_quantity,
                           d.consumption_result, d.reason_code,
                           d.intelligence_tier, d.watchlist_included""" + lever_col + """
                    FROM orb_decision_attribution d
                    WHERE d.session_id = :sid
                    ORDER BY d.decision_timestamp
                """),
                {"sid": session_id},
            )
        has_gate_columns = True
    except SQLAlchemyError as exc:
        logger.info("decision_gate_columns_unavailable", err=str(exc)[:200])
        # Pre-0068 schema: intelligence_tier and watchlist_included don't exist yet
        attr_q = await db.execute(
            text("""
                SELECT d.id, d.signal_id, d.symbol, d.candidate_snapshot_id,
                       d.intelligence_ids_considered, d.intelligence_receipt_time,
                       d.decision_timestamp, d.policy_id, d.policy_version,
                       d.baseline_quantity, d.shadow_quantity, d.actual_quantity,
                       d.consumption_result, d.reason_code""" + lever_col + """
                FROM orb_decision_attribution d
                WHERE d.session_id = :sid
                ORDER BY d.decision_timestamp
            """),
            {"sid": session_id},
        )
        has_gate_columns = False

    decisions = []
    for a in attr_q.fetchall():
        d = {
            "decision_id": str(a.id),
            "signal_id": a.signal_id,
            "symbol": a.symbol,
            "candidate_snapshot_id": a.candidate_snapshot_id,
            "intelligence_ids_considered": list(a.intelligence_ids_considered or []),
            "intelligence_receipt_time": a.intelligence_receipt_time.isoformat()
            if a.intelligence_receipt_time
            else None,
            "decision_timestamp": a.decision_timestamp.isoformat()
            if a.decision_timestamp
            else None,
            "policy_id": a.policy_id,
            "policy_version": a.policy_version,
            "baseline_quantity": a.baseline_quantity,
            "shadow_quantity": a.shadow_quantity,  # deprecated; None for 0068+ records
            "actual_quantity": a.actual_quantity,
            "consumption_result": a.consumption_result,
            "reason_code": a.reason_code,
            # 0068 intelligence gate columns (None if schema predates migration)
            "intelligence_tier": getattr(a, "intelligence_tier", None)
            if has_gate_columns
            else None,
            "watchlist_included": getattr(a, "watchlist_included", None)
            if has_gate_columns
            else None,
            # 0079 per-lever counterfactual attribution ([] if schema predates it)
            "lever_effects": _lever_effects(getattr(a, "lever_effects", None))
            if has_lever_effects
            else [],
        }
        decisions.append(d)

    obs_at = datetime.now(UTC).isoformat()
    snap_id = _snap_id("DECISION", session_id, obs_at)
    return {
        "snapshot_id": snap_id,
        "snapshot_type": "DECISION",
        "context": _context(sess, "PAPER_ACTUAL"),
        "source_ref": f"orb_sessions/{session_id}/decisions",
        "content_digest": snap_id,
        "observed_at": obs_at,
        "available_at": obs_at,
        "quality": "COMPLETE" if decisions else "PARTIAL",
        "payload": {
            "decisions": decisions,
            "decision_count": len(decisions),
        },
        "limitations": [
            "shadow_quantity is hypothetical only — actual_quantity was submitted to broker",
            "intelligence_ids_applied is empty in shadow mode",
            "lever_effects: per-lever qty_before/qty_after in application order; "
            "eligibility_exclusion vetoes are in SIGNALS (decision ELIGIBILITY_EXCLUDED:*)",
        ],
    }


@router.get("/signals", dependencies=[Depends(_require_reader)])
async def signals_snapshot(
    session_id: str = Query(..., description="ORB session ID"),
    db: AsyncSession = Depends(_db_session),
) -> dict[str, Any]:
    """Export every breakout signal for a session — approved AND rejected.

    orb_signals records each time a price crossed above OR high with 60-second
    confirmation, including the exact rejection reason when no entry was submitted.
    This is the primary source for understanding which stocks were candidates,
    which broke out, and why each signal was accepted or rejected.
    """
    sess_q = await db.execute(
        text(
            "SELECT id, session, strategy_version, config_digest, feed, scope, frozen_at, "
            "session_stats "
            "FROM orb_sessions WHERE id=:sid"
        ),
        {"sid": session_id},
    )
    sess = sess_q.fetchone()
    if sess is None:
        raise HTTPException(404, f"Session {session_id!r} not found")

    # 0080 lever_effects on rejected signals: probed via the catalog (a missing column
    # must not abort the transaction).
    try:
        has_sig_levers = bool(
            (
                await db.execute(
                    text(
                        "SELECT 1 FROM information_schema.columns"
                        " WHERE table_name = 'orb_signals' AND column_name = 'lever_effects'"
                    )
                )
            ).scalar()
        )
    except SQLAlchemyError as exc:
        logger.info("signal_lever_effects_probe_failed", err=str(exc)[:200])
        has_sig_levers = False
    sig_lever_col = ", s.lever_effects" if has_sig_levers else ""
    rows = (
        await db.execute(
            text("""
            SELECT s.id, s.symbol, s.signal_type, s.or_high, s.trigger_price,
                   s.trigger_time, s.observed_at, s.bid, s.ask, s.spread,
                   s.quantity, s.decision, s.rejection_reason, s.created_at""" + sig_lever_col + """
            FROM orb_signals s
            WHERE s.session_id = :sid
            ORDER BY s.trigger_time
        """),
            {"sid": session_id},
        )
    ).fetchall()

    signals = []
    for r in rows:
        signals.append(
            {
                "signal_id": r.id,
                "symbol": r.symbol,
                "signal_type": r.signal_type,
                "or_high": str(r.or_high) if r.or_high else None,
                "trigger_price": str(r.trigger_price) if r.trigger_price else None,
                "trigger_time": r.trigger_time.isoformat() if r.trigger_time else None,
                "observed_at": r.observed_at.isoformat() if r.observed_at else None,
                "bid": str(r.bid) if r.bid else None,
                "ask": str(r.ask) if r.ask else None,
                "spread": str(r.spread) if r.spread else None,
                "quantity": r.quantity,
                "decision": r.decision,  # "ENTRY_SUBMITTED" or "REJECTED"
                "rejection_reason": r.rejection_reason,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                # 0080: levers that acted on a sizing rejection ([] otherwise / pre-0080)
                "lever_effects": _lever_effects(getattr(r, "lever_effects", None))
                if has_sig_levers
                else [],
            }
        )

    obs_at = datetime.now(UTC).isoformat()
    snap_id = _snap_id("SIGNALS", session_id, obs_at)
    return {
        "snapshot_id": snap_id,
        "snapshot_type": "SIGNALS",
        "context": _context(sess, "PAPER_ACTUAL"),
        "source_ref": f"orb_sessions/{session_id}/signals",
        "content_digest": snap_id,
        "observed_at": obs_at,
        "available_at": obs_at,
        "quality": "COMPLETE",
        "payload": {
            "signals": signals,
            "total": len(signals),
            "submitted": sum(1 for s in signals if s["decision"] == "ENTRY_SUBMITTED"),
            "rejected": sum(1 for s in signals if s["decision"] == "REJECTED"),
        },
        "limitations": [],
    }


@router.get("/premarket-scan", dependencies=[Depends(_require_reader)])
async def premarket_scan_snapshot(
    session_id: str = Query(..., description="ORB session ID"),
    db: AsyncSession = Depends(_db_session),
) -> dict[str, Any]:
    """Export the raw pre-market scan candidates for a session.

    Returns up to 200 TradingView gap movers fetched before market open,
    before any ATR/ADV/RVOL filtering is applied. Shows the full 8 AM
    starting universe so the dashboard can display the pipeline from
    scan → filter → OR collection → candidates frozen → entry.
    """
    sess_q = await db.execute(
        text(
            "SELECT id, session, strategy_version, config_digest, feed, scope, frozen_at, "
            "session_stats "
            "FROM orb_sessions WHERE id=:sid"
        ),
        {"sid": session_id},
    )
    sess = sess_q.fetchone()
    if sess is None:
        raise HTTPException(404, f"Session {session_id!r} not found")

    scan_q = await db.execute(
        text("""
            SELECT source, scanned_at, total_returned, candidates
            FROM orb_premarket_scans
            WHERE session_id = :sid
            ORDER BY scanned_at
            LIMIT 1
        """),
        {"sid": session_id},
    )
    scan = scan_q.fetchone()

    obs_at = datetime.now(UTC).isoformat()
    snap_id = _snap_id("PREMARKET_SCAN", session_id, obs_at)

    if scan is None:
        return {
            "snapshot_id": snap_id,
            "snapshot_type": "PREMARKET_SCAN",
            "context": _context(sess, "PAPER_ACTUAL"),
            "quality": "UNAVAILABLE",
            "payload": {"candidates": [], "total_returned": 0},
            "limitations": ["No pre-market scan data for this session — requires migration 0069"],
        }

    return {
        "snapshot_id": snap_id,
        "snapshot_type": "PREMARKET_SCAN",
        "context": _context(sess, "PAPER_ACTUAL"),
        "source_ref": f"orb_sessions/{session_id}/premarket-scan",
        "content_digest": snap_id,
        "observed_at": obs_at,
        "available_at": obs_at,
        "quality": "COMPLETE",
        "payload": {
            "source": scan.source,
            "scanned_at": scan.scanned_at.isoformat() if scan.scanned_at else None,
            "total_returned": scan.total_returned,
            "candidates": scan.candidates,
        },
        "limitations": [],
    }


@router.get("/strategy-config", dependencies=[Depends(_require_reader)])
async def strategy_config() -> dict[str, Any]:
    """Return the active strategy rule manifest (parameter values and provenance).

    Shows RVOL threshold, OR window duration, entry cutoff, risk per trade, and
    all other parameters so a dashboard can explain WHY a stock was filtered or
    HOW position sizes are calculated — no guessing required.

    Provenance labels:
      PUBLISHED_RULE = from the original Zarattini 2024 research paper
      ALT_ADAPTATION = modified for this deployment (value may differ from paper)
    """
    from app.research import alt_orb

    cfg = alt_orb.config()
    return {
        "strategy_id": "ALT-ORB-01",
        "strategy_version": f"{alt_orb.ID}.{alt_orb.VERSION}",
        "config_digest": cfg["digest"],
        "rules": [
            {
                "key": key,
                "value": str(val) if not isinstance(val, (bool, int, str)) else val,
                "provenance": prov,
                "note": note if len(entry) > 2 else None,
            }
            for key, entry in alt_orb.RULE_MANIFEST.items()
            for val, prov, *rest in [entry]
            for note in [rest[0] if rest else None]
        ],
    }


@router.get("/aggregate-performance", dependencies=[Depends(_require_reader)])
async def aggregate_performance(
    days: int = Query(30, ge=1, le=365, description="Lookback window in trading days"),
    db: AsyncSession = Depends(_db_session),
) -> dict[str, Any]:
    """Cross-session aggregate performance metrics for the P&L chart and scorecard.

    Returns win rate, profit factor, gross P&L, and per-session breakdown
    over the requested lookback window. The UI can use this to build weekly/
    monthly performance charts without parsing individual trade records.
    """
    rows = (
        await db.execute(
            text("""
            SELECT
                s.session,
                COUNT(p.id)                                           AS trades,
                SUM(p.realized_pnl_usd)                              AS gross_pnl,
                COUNT(CASE WHEN p.realized_pnl_usd > 0 THEN 1 END)  AS wins,
                COUNT(CASE WHEN p.realized_pnl_usd <= 0 THEN 1 END) AS losses,
                SUM(CASE WHEN p.realized_pnl_usd > 0
                         THEN p.realized_pnl_usd ELSE 0 END) AS gross_wins,
                SUM(CASE WHEN p.realized_pnl_usd < 0
                         THEN ABS(p.realized_pnl_usd) ELSE 0 END) AS gross_losses
            FROM orb_positions p
            JOIN orb_sessions s ON s.id = p.session_id
            WHERE p.closed_at IS NOT NULL
              AND p.realized_pnl_usd IS NOT NULL
              AND s.session >= CURRENT_DATE - INTERVAL '1 day' * :days
            GROUP BY s.session
            ORDER BY s.session DESC
        """),
            {"days": days},
        )
    ).fetchall()

    sessions = []
    total_trades = total_wins = 0
    total_pnl = gross_wins = gross_losses = 0.0

    for r in rows:
        pnl = float(r.gross_pnl or 0)
        gw = float(r.gross_wins or 0)
        gl = float(r.gross_losses or 0)
        sessions.append(
            {
                "session_date": str(r.session),
                "trades": r.trades,
                "wins": r.wins,
                "losses": r.losses,
                "gross_pnl": round(pnl, 2),
                "win_rate": round(r.wins / r.trades * 100, 1) if r.trades else 0,
            }
        )
        total_trades += r.trades
        total_wins += r.wins
        total_pnl += pnl
        gross_wins += gw
        gross_losses += gl

    profit_factor = round(gross_wins / gross_losses, 2) if gross_losses > 0 else None

    return {
        "days": days,
        "total_trades": total_trades,
        "total_wins": total_wins,
        "total_losses": total_trades - total_wins,
        "win_rate_pct": round(total_wins / total_trades * 100, 1) if total_trades else 0,
        "gross_pnl": round(total_pnl, 2),
        "profit_factor": profit_factor,
        "sessions": sessions,
        "limitations": ["Net P&L unavailable — broker commission data not stored"],
    }


@router.get("/candidate-heat", dependencies=[Depends(_require_reader)])
async def candidate_heat(
    session_id: str = Query(..., description="ORB session ID"),
    db: AsyncSession = Depends(_db_session),
) -> dict[str, Any]:
    """OR quality heatmap — per-candidate grid for a session.

    For each frozen candidate: OR width, direction, RVOL rank, signal outcome,
    and realized P&L. Gives the full picture of which candidates had good setups,
    which produced signals, and which actually filled and profited.
    """
    sess_q = await db.execute(
        text("SELECT id, session, frozen_at FROM orb_sessions WHERE id=:sid"),
        {"sid": session_id},
    )
    sess = sess_q.fetchone()
    if sess is None:
        raise HTTPException(404, f"Session {session_id!r} not found")

    rows = (
        await db.execute(
            text("""
            SELECT
                o.symbol,
                o.or_high, o.or_low, o.or_open, o.or_close, o.or_volume,
                o.rvol, o.rvol_rank, o.is_bullish,
                o.entry_limit, o.stop_reference,
                s.decision, s.rejection_reason,
                s.trigger_price, s.trigger_time,
                p.state          AS position_state,
                p.actual_avg_entry,
                p.actual_stop_price,
                p.realized_pnl_usd,
                p.closed_at
            FROM orb_opening_ranges o
            LEFT JOIN orb_signals s
                   ON s.session_id = o.session_id AND s.symbol = o.symbol
            LEFT JOIN orb_positions p
                   ON p.session_id = o.session_id AND p.symbol = o.symbol
                  AND p.state NOT IN ('REJECTED', 'CANDIDATE')
            WHERE o.session_id = :sid
            ORDER BY o.rvol_rank
        """),
            {"sid": session_id},
        )
    ).fetchall()

    candidates = []
    for r in rows:
        or_range = float(r.or_high - r.or_low) if r.or_high and r.or_low else None
        or_range_pct = round(or_range / float(r.or_low) * 100, 2) if or_range and r.or_low else None
        candidates.append(
            {
                "symbol": r.symbol,
                "rvol_rank": r.rvol_rank,
                "rvol": str(r.rvol) if r.rvol else None,
                "or_range_pct": or_range_pct,
                "is_bullish": r.is_bullish,
                "or_volume": r.or_volume,
                "entry_limit": str(r.entry_limit) if r.entry_limit else None,
                "stop_reference": str(r.stop_reference) if r.stop_reference else None,
                "signal_decision": r.decision,
                "rejection_reason": r.rejection_reason,
                "trigger_price": str(r.trigger_price) if r.trigger_price else None,
                "trigger_time": r.trigger_time.isoformat() if r.trigger_time else None,
                "position_state": r.position_state,
                "fill_price": str(r.actual_avg_entry) if r.actual_avg_entry else None,
                "stop_price": str(r.actual_stop_price) if r.actual_stop_price else None,
                "realized_pnl": str(r.realized_pnl_usd) if r.realized_pnl_usd else None,
                "closed_at": r.closed_at.isoformat() if r.closed_at else None,
            }
        )

    return {
        "session_id": session_id,
        "session_date": str(sess.session),
        "candidates": candidates,
        "count": len(candidates),
    }


@router.get("/rejection-stats", dependencies=[Depends(_require_reader)])
async def rejection_stats(
    days: int = Query(30, ge=1, le=365),
    db: AsyncSession = Depends(_db_session),
) -> dict[str, Any]:
    """Rejection reason distribution — which parameter is the binding constraint?

    Shows which rejection reasons dominate over the lookback window.
    Use this to tune RVOL threshold, entry cutoff, and intelligence gate.
    Example: if PRICE_EXCEEDS_LIMIT dominates, stocks are running too fast
    before entries can fire — a market order or wider TTL would help.
    """
    rows = (
        await db.execute(
            text("""
            SELECT
                COALESCE(rejection_reason, 'ELIGIBLE') AS reason,
                COUNT(*)                                AS count
            FROM orb_signals
            WHERE created_at >= NOW() - INTERVAL '1 day' * :days
            GROUP BY COALESCE(rejection_reason, 'ELIGIBLE')
            ORDER BY count DESC
        """),
            {"days": days},
        )
    ).fetchall()

    total = sum(r._mapping["count"] for r in rows)
    return {
        "days": days,
        "total_signals": total,
        "breakdown": [
            {
                "reason": r.reason,
                "count": r._mapping["count"],
                "pct": round(r._mapping["count"] / total * 100, 1) if total else 0,
            }
            for r in rows
        ],
    }


@router.get("/intelligence-accuracy", dependencies=[Depends(_require_reader)])
async def intelligence_accuracy(
    db: AsyncSession = Depends(_db_session),
) -> dict[str, Any]:
    """P&L by intelligence tier — does the AI gate actually add value?

    Compares average realized P&L for trades where the AI rated the candidate
    approved / doubtful / unranked. This is the primary feedback loop for
    validating whether the intelligence pipeline improves trade selection.
    """
    rows = (
        await db.execute(
            text("""
            SELECT
                COALESCE(d.intelligence_tier, 'unranked') AS tier,
                COUNT(p.id)                               AS trades,
                AVG(p.realized_pnl_usd)                  AS avg_pnl,
                SUM(p.realized_pnl_usd)                  AS total_pnl,
                COUNT(CASE WHEN p.realized_pnl_usd > 0 THEN 1 END) AS wins
            FROM orb_positions p
            JOIN orb_sessions s ON s.id = p.session_id
            LEFT JOIN orb_decision_attribution d
                   ON d.symbol = p.symbol AND d.session_id = p.session_id
            WHERE p.closed_at IS NOT NULL
              AND p.realized_pnl_usd IS NOT NULL
            GROUP BY COALESCE(d.intelligence_tier, 'unranked')
            ORDER BY avg_pnl DESC NULLS LAST
        """),
        )
    ).fetchall()

    return {
        "by_tier": [
            {
                "tier": r.tier,
                "trades": r.trades,
                "wins": r.wins,
                "win_rate": round(r.wins / r.trades * 100, 1) if r.trades else 0,
                "avg_pnl": round(float(r.avg_pnl), 2) if r.avg_pnl else None,
                "total_pnl": round(float(r.total_pnl), 2) if r.total_pnl else None,
            }
            for r in rows
        ],
        "limitations": [
            "JOIN is approximate — requires same session_id and symbol match",
            "Meaningful only after 20+ completed trades per tier",
        ],
    }
