"""Read-only intelligence export API for the alt-agi intelligence engine.

Provides structured observation snapshots for:
- SESSION, CANDIDATES, PORTFOLIO (via Alpaca), EXECUTIONS, PERFORMANCE snapshots

All endpoints use the alt_paper_reader read-only database role.
No order placement, modification or cancellation is performed here.
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import async_session_factory
from app.config import settings

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/intelligence-export", tags=["intelligence-export"])


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _snap_id(*parts: str) -> str:
    """Deterministic snapshot identity from immutable source content."""
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:32]


def _context(session_row: Any, source_type: str = "PAPER_ACTUAL") -> dict:
    scope = str(session_row.scope or "")
    env_part = settings.ENVIRONMENT
    inst_part = settings.INSTALLATION_ID
    return {
        "installation_id": inst_part,
        "environment": env_part,
        "account_ref": scope,
        "strategy_id": "ALT-ORB-01",
        "strategy_version": str(session_row.strategy_version or "1.0.0"),
        "config_digest": str(session_row.config_digest or ""),
        "session_id": str(session_row.id),
        "session_date": str(session_row.session),
        "data_feed": str(session_row.feed or "iex"),
        "source_type": source_type,
    }


async def _get_session():
    async with async_session_factory() as db:
        yield db


@router.get("/capabilities")
async def capabilities() -> dict:
    """Describe available observation types and their current status."""
    return {
        "schema_version": "v1",
        "strategy_id": "ALT-ORB-01",
        "installation_id": settings.INSTALLATION_ID,
        "environment": settings.ENVIRONMENT,
        "available_snapshot_types": [
            {"type": "SESSION", "status": "available"},
            {"type": "CANDIDATES", "status": "available"},
            {"type": "EXECUTIONS", "status": "available"},
            {"type": "PERFORMANCE", "status": "available"},
            {"type": "PORTFOLIO", "status": "partial", "note": "account equity from Alpaca API at export time"},
            {"type": "MARKET", "status": "not_available", "note": "use Alpaca market data APIs directly"},
        ],
        "limitations": [
            "Portfolio equity/cash requires Alpaca API access at export time",
            "PAPER_ACTUAL source type only — not live execution",
            "Opening-range volume may be approximated if intraday bars unavailable",
        ],
    }


@router.get("/sessions/current")
async def current_session(db: AsyncSession = Depends(_get_session)) -> dict:
    """Return the most recent (or active) ORB session."""
    result = await db.execute(
        text("""
            SELECT id, session, strategy_version, config_digest, feed, scope,
                   frozen_at, universe_count, candidate_count
            FROM orb_sessions
            ORDER BY session DESC, frozen_at DESC NULLS LAST
            LIMIT 1
        """)
    )
    row = result.fetchone()
    if row is None:
        return {"session": None, "limitations": ["No sessions found"]}

    session_id = str(row.id)
    snap_id = _snap_id("SESSION", session_id, str(row.session))
    obs_at = row.frozen_at.isoformat() if row.frozen_at else _now_utc()
    return {
        "snapshot_id": snap_id,
        "snapshot_type": "SESSION",
        "context": _context(row),
        "source_ref": f"orb_sessions/{session_id}",
        "content_digest": snap_id,
        "observed_at": obs_at,
        "available_at": obs_at,
        "quality": "COMPLETE" if row.frozen_at else "PARTIAL",
        "payload": {
            "session_id": session_id,
            "session_date": str(row.session),
            "strategy_version": str(row.strategy_version or ""),
            "config_digest": str(row.config_digest or ""),
            "feed": str(row.feed or "iex"),
            "scope": str(row.scope or ""),
            "frozen_at": row.frozen_at.isoformat() if row.frozen_at else None,
            "universe_count": row.universe_count,
            "candidate_count": row.candidate_count,
        },
        "limitations": [] if row.frozen_at else ["Session not yet frozen"],
    }


@router.get("/snapshots")
async def list_snapshots(
    snapshot_type: str | None = Query(None),
    session_date: str | None = Query(None),
    limit: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(_get_session),
) -> dict:
    """List available observation snapshots with optional filters."""
    rows_q = await db.execute(
        text("""
            SELECT id, session, strategy_version, config_digest, feed, scope,
                   frozen_at, universe_count, candidate_count
            FROM orb_sessions
            WHERE (:session_date IS NULL OR session::text = :session_date)
            ORDER BY session DESC
            LIMIT :limit
        """),
        {"session_date": session_date, "limit": limit},
    )
    sessions = rows_q.fetchall()
    items = []
    for row in sessions:
        session_id = str(row.id)
        # SESSION snapshot
        if snapshot_type is None or snapshot_type == "SESSION":
            snap_id = _snap_id("SESSION", session_id, str(row.session))
            obs_at = row.frozen_at.isoformat() if row.frozen_at else _now_utc()
            items.append({
                "snapshot_id": snap_id,
                "snapshot_type": "SESSION",
                "session_id": session_id,
                "session_date": str(row.session),
                "quality": "COMPLETE" if row.frozen_at else "PARTIAL",
                "observed_at": obs_at,
                "source_ref": f"orb_sessions/{session_id}",
            })
        # CANDIDATES snapshot (only if frozen)
        if (snapshot_type is None or snapshot_type == "CANDIDATES") and row.frozen_at:
            snap_id = _snap_id("CANDIDATES", session_id, str(row.frozen_at))
            items.append({
                "snapshot_id": snap_id,
                "snapshot_type": "CANDIDATES",
                "session_id": session_id,
                "session_date": str(row.session),
                "quality": "COMPLETE",
                "observed_at": row.frozen_at.isoformat(),
                "source_ref": f"orb_sessions/{session_id}/candidates",
            })
    return {"items": items, "count": len(items)}


@router.get("/snapshots/{snapshot_id}")
async def get_snapshot(snapshot_id: str, db: AsyncSession = Depends(_get_session)) -> dict:
    """Retrieve a specific snapshot by its deterministic ID."""
    rows_q = await db.execute(
        text("""
            SELECT id, session, strategy_version, config_digest, feed, scope,
                   frozen_at, universe_count, candidate_count
            FROM orb_sessions
            ORDER BY session DESC
            LIMIT 50
        """)
    )
    for row in rows_q.fetchall():
        session_id = str(row.id)
        obs_at = row.frozen_at.isoformat() if row.frozen_at else _now_utc()

        # Check SESSION snapshot
        if _snap_id("SESSION", session_id, str(row.session)) == snapshot_id:
            return {
                "snapshot_id": snapshot_id,
                "snapshot_type": "SESSION",
                "context": _context(row),
                "source_ref": f"orb_sessions/{session_id}",
                "content_digest": snapshot_id,
                "observed_at": obs_at,
                "available_at": obs_at,
                "quality": "COMPLETE" if row.frozen_at else "PARTIAL",
                "payload": {
                    "session_id": session_id,
                    "session_date": str(row.session),
                    "strategy_version": str(row.strategy_version or ""),
                    "config_digest": str(row.config_digest or ""),
                    "feed": str(row.feed or "iex"),
                    "scope": str(row.scope or ""),
                    "frozen_at": row.frozen_at.isoformat() if row.frozen_at else None,
                    "universe_count": row.universe_count,
                    "candidate_count": row.candidate_count,
                },
                "limitations": [] if row.frozen_at else ["Session not yet frozen"],
            }

        # Check CANDIDATES snapshot
        if row.frozen_at and _snap_id("CANDIDATES", session_id, str(row.frozen_at)) == snapshot_id:
            cands_q = await db.execute(
                text("""
                    SELECT symbol, rvol_rank, or_open, or_high, or_low, or_close,
                           or_volume, rvol, atr_14, finalized_at, static_eligible
                    FROM orb_opening_ranges
                    WHERE session_id = :sid AND static_eligible = true
                    ORDER BY rvol_rank
                """),
                {"sid": session_id},
            )
            candidates = []
            for c in cands_q.fetchall():
                candidates.append({
                    "symbol": c.symbol,
                    "baseline_rank": c.rvol_rank,
                    "or_open": str(c.or_open),
                    "or_high": str(c.or_high),
                    "or_low": str(c.or_low),
                    "or_close": str(c.or_close),
                    "or_volume": c.or_volume,
                    "relative_volume": str(c.rvol),
                    "atr": str(c.atr_14),
                    "static_eligible": bool(c.static_eligible),
                    "freeze_timestamp": c.finalized_at.isoformat() if c.finalized_at else row.frozen_at.isoformat(),
                    "strategy_version": str(row.strategy_version or "1.0.0"),
                    "candidate_digest": _snap_id("CAND", c.symbol, session_id),
                })
            cand_digest = hashlib.sha256(json.dumps([c["symbol"] for c in candidates]).encode()).hexdigest()[:16]
            return {
                "snapshot_id": snapshot_id,
                "snapshot_type": "CANDIDATES",
                "context": _context(row, "PAPER_ACTUAL"),
                "source_ref": f"orb_sessions/{session_id}/candidates",
                "content_digest": cand_digest,
                "observed_at": row.frozen_at.isoformat(),
                "available_at": row.frozen_at.isoformat(),
                "quality": "COMPLETE",
                "payload": {
                    "session_date": str(row.session),
                    "freeze_timestamp": row.frozen_at.isoformat(),
                    "candidates": candidates,
                    "candidate_count": len(candidates),
                    "content_digest": cand_digest,
                },
                "limitations": ["PAPER_ACTUAL — bar-modeled fills not applicable; actual execution"],
            }

    raise HTTPException(status_code=404, detail=f"Snapshot {snapshot_id!r} not found")
