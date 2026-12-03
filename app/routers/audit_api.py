from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.database import get_db
from app.services.audit import verify_chain_range

router = APIRouter(prefix="/audit", tags=["audit"])


@router.get("/events", response_model=list[dict])
async def list_audit_events(
    scope: str | None = Query(None),
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    from sqlalchemy import select

    from app.models.audit import AuditEvent

    if scope is not None and scope != user.scope:
        raise HTTPException(403, {"error": "FORBIDDEN"})
    q = select(AuditEvent).where(AuditEvent.scope == user.scope)
    result = await db.execute(q.order_by(AuditEvent.sequence).limit(100))
    events = result.scalars().all()
    return [
        {
            "id": str(e.id),
            "scope": e.scope,
            "sequence": e.sequence,
            "event_id": e.event_id,
            "event_type": e.event_type,
            "actor": e.actor,
            "timestamp_utc": e.timestamp_utc.isoformat(),
            "event_hash": e.event_hash,
        }
        for e in events
    ]


@router.get("/verification", response_model=dict)
async def verify_audit_range(
    scope: str | None = Query(None),
    from_sequence: int = Query(1),
    to_sequence: int | None = Query(None),
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> dict:
    if scope is not None and scope != user.scope:
        raise HTTPException(403, {"error": "FORBIDDEN"})
    ok, detail = await verify_chain_range(
        db,
        scope=user.scope,
        from_sequence=from_sequence,
        to_sequence=to_sequence,
    )
    return {"verified": ok, "detail": detail}
