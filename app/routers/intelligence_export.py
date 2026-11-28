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
import logging
import secrets
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import async_session_factory
from app.config import settings

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/intelligence-export", tags=["intelligence-export"])

_bearer = HTTPBearer(auto_error=False)


def _require_reader(
    key: Optional[str] = Header(None, alias="X-API-Key"),
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
) -> None:
    """Verify AGENT_API_KEY. Rejects missing or invalid credentials."""
    supplied = key or (credentials.credentials if credentials else "")
    agent_key = getattr(settings, "AGENT_API_KEY", "") or ""
    if not agent_key:
        raise HTTPException(503, {"error": "EXPORT_NOT_CONFIGURED", "detail": "AGENT_API_KEY not set"})
    if not supplied or not secrets.compare_digest(supplied.encode(), agent_key.encode()):
        raise HTTPException(401, {"error": "UNAUTHORIZED", "detail": "Valid AGENT_API_KEY required"})


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _snap_id(*parts: str) -> str:
    """Canonical SHA-256 snapshot ID from immutable source content."""
    payload = json.dumps(list(parts), separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def _context(row: Any, source_type: str = "PAPER_ACTUAL") -> dict:
    """Build canonical StrategyContext. Uses ALTOGUARDA_PAPER_ACCOUNT_ID, not scope string."""
    account_ref = getattr(settings, "ALTOGUARDA_PAPER_ACCOUNT_ID", "") or str(getattr(row, "scope", ""))
    return {
        "installation_id": str(getattr(settings, "INSTALLATION_ID", "")),
        "environment": str(getattr(settings, "ENVIRONMENT", "paper")),
        "account_ref": account_ref,
        "strategy_id": "ALT-ORB-01",
        "strategy_version": str(getattr(row, "strategy_version", "") or ""),
        "config_digest": str(getattr(row, "config_digest", "") or ""),
        "session_id": str(getattr(row, "id", "")),
        "session_date": str(getattr(row, "session", "")),
        "data_feed": str(getattr(row, "feed", "") or "iex"),
        "source_type": source_type,
    }


async def _db_session():
    async with async_session_factory() as db:
        yield db


@router.get("/capabilities", dependencies=[Depends(_require_reader)])
async def capabilities() -> dict:
    """Available observation types and their current status."""
    return {
        "schema_version": "v1",
        "strategy_id": "ALT-ORB-01",
        "installation_id": str(getattr(settings, "INSTALLATION_ID", "")),
        "environment": str(getattr(settings, "ENVIRONMENT", "paper")),
        "available_snapshot_types": [
            {"type": "SESSION", "status": "available"},
            {"type": "CANDIDATES", "status": "available", "note": "Only after candidate freeze"},
            {"type": "EXECUTIONS", "status": "partial", "note": "Commands and positions; costs unavailable"},
            {"type": "PERFORMANCE", "status": "partial", "note": "Gross P&L from closed positions only"},
            {"type": "PORTFOLIO", "status": "partial", "note": "Strategy exposure; account equity requires Alpaca API"},
            {"type": "MARKET", "status": "not_available", "note": "Use Alpaca market data APIs directly"},
        ],
        "limitations": [
            "Account equity and cash require Alpaca API — not stored in PostgreSQL",
            "PAPER_ACTUAL source type only",
            "Order cost/commission data unavailable",
            "orb_commands are order intents, not confirmed broker fills",
        ],
    }


@router.get("/sessions/current", dependencies=[Depends(_require_reader)])
async def current_session(db: AsyncSession = Depends(_db_session)) -> dict:
    """Return the most recent ORB session."""
    result = await db.execute(
        text("""
            SELECT id, session, strategy_version, config_digest, feed, scope,
                   frozen_at, universe_count, candidate_count
            FROM orb_sessions
            ORDER BY session DESC, created_at DESC
            LIMIT 1
        """)
    )
    row = result.fetchone()
    if row is None:
        return {"session": None, "limitations": ["No sessions found"]}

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
            "strategy_version": str(row.strategy_version or ""),
            "config_digest": str(row.config_digest or ""),
            "feed": str(row.feed or "iex"),
            "scope": str(row.scope or ""),
            "frozen_at": row.frozen_at.isoformat() if row.frozen_at else None,
            "universe_count": row.universe_count,
            "candidate_count": row.candidate_count,
        },
        "limitations": ["Session not yet frozen — candidates unavailable"] if not row.frozen_at else [],
    }


@router.get("/snapshots", dependencies=[Depends(_require_reader)])
async def list_snapshots(
    snapshot_type: Optional[str] = Query(None),
    session_date: Optional[str] = Query(None),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(_db_session),
) -> dict:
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
            items.append({
                "snapshot_id": snap_id,
                "snapshot_type": "SESSION",
                "session_date": str(row.session),
                "quality": "COMPLETE" if row.frozen_at else "PARTIAL",
                "observed_at": obs_at,
                "source_ref": f"orb_sessions/{row.id}",
            })
        if (snapshot_type is None or snapshot_type == "CANDIDATES") and row.frozen_at:
            snap_id = _snap_id("CANDIDATES", str(row.id), row.frozen_at.isoformat(), str(row.config_digest))
            items.append({
                "snapshot_id": snap_id,
                "snapshot_type": "CANDIDATES",
                "session_date": str(row.session),
                "quality": "COMPLETE",
                "observed_at": row.frozen_at.isoformat(),
                "source_ref": f"orb_sessions/{row.id}/candidates",
            })
    return {"items": items, "count": len(items), "limit": limit, "offset": offset}


@router.get("/snapshots/{snapshot_id}", dependencies=[Depends(_require_reader)])
async def get_snapshot(snapshot_id: str, db: AsyncSession = Depends(_db_session)) -> dict:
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
            cand_snap_id = _snap_id("CANDIDATES", str(row.id), row.frozen_at.isoformat(), str(row.config_digest))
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
                        "CAND", c.symbol, str(row.id),
                        c.finalized_at.isoformat() if c.finalized_at else "",
                    )
                    candidates.append({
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
                            c.finalized_at.isoformat() if c.finalized_at else row.frozen_at.isoformat()
                        ),
                        "strategy_version": str(row.strategy_version or ""),
                        "candidate_digest": cand_digest,
                    })
                content = json.dumps(
                    {"symbols": [c["symbol"] for c in candidates],
                     "config_digest": str(row.config_digest)},
                    sort_keys=True,
                )
                payload_digest = hashlib.sha256(content.encode()).hexdigest()[:32]
                return {
                    "snapshot_id": snapshot_id,
                    "snapshot_type": "CANDIDATES",
                    "context": _context(row, "PAPER_ACTUAL"),
                    "source_ref": f"orb_sessions/{row.id}/candidates",
                    "content_digest": payload_digest,
                    "observed_at": row.frozen_at.isoformat(),
                    "available_at": row.frozen_at.isoformat(),
                    "quality": "COMPLETE" if candidates else "UNAVAILABLE",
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
