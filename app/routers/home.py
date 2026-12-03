from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.brokers.alpaca_order_terms import profile_vetoes
from app.config import settings
from app.database import get_db
from app.models.account import Account
from app.models.activity import ActivityEvent
from app.services import projection_service

router = APIRouter(tags=["home"])
Owner = Annotated[User, Depends(require_auth)]
Database = Annotated[AsyncSession, Depends(get_db)]


@router.get("/home", operation_id="getNextMove")
async def get_next_move(user: Owner, db: Database):
    data = await projection_service.get_home_next_move(db, user.scope)
    now = datetime.now(UTC)
    kind = {
        "UNPROTECTED_POSITION": "INCIDENT",
        "UNRESOLVED_OUTCOME": "RECEIPT",
        "ACTIONABLE_TRADE": "TICKET",
        "DATA_GAP": "DATA_GAP",
    }[data["category"]]
    primary = dict(
        decisionId=data.get("reference_id", data["category"]),
        kind=kind,
        headline=data["description"],
        observedAt=now,
        reasonCodes=[data["category"]],
        allowedActions=["getTicket"] if kind == "TICKET" else [],
    )
    return dict(
        mode=settings.TRADING_MODE.value,
        asOf=now,
        coverage="PARTIAL",
        primary=primary,
        outstanding=[],
    )


@router.get("/activity", operation_id="listActivity")
async def list_activity(
    user: Owner, db: Database, cursor: str | None = None, decisionId: str | None = None
):
    q = select(ActivityEvent).where(ActivityEvent.scope == user.scope)
    if decisionId:
        q = q.where(ActivityEvent.reference_id == decisionId)
    if cursor:
        tail = await db.scalar(q.where(ActivityEvent.id == cursor))
        if tail is None:
            raise HTTPException(400, {"error": "INVALID_CURSOR"})
        from sqlalchemy import tuple_

        q = q.where(
            tuple_(ActivityEvent.occurred_at, ActivityEvent.id) < tuple_(tail.occurred_at, tail.id)
        )
    rows = (
        await db.scalars(
            q.order_by(ActivityEvent.occurred_at.desc(), ActivityEvent.id.desc()).limit(101)
        )
    ).all()
    return dict(
        nextCursor=rows[99].id if len(rows) > 100 else None,
        items=[
            dict(
                eventId=e.id,
                resourceId=e.reference_id or e.id,
                kind=e.event_type,
                status="RECORDED",
                headline=e.description,
                occurredAt=e.occurred_at,
                mode=settings.TRADING_MODE.value,
                evidenceKind="DESK_ACTIVITY",
            )
            for e in rows[:100]
        ],
    )


@router.get("/session", operation_id="getSession")
async def get_session(user: Owner, db: Database):
    ids = await db.scalars(
        select(Account.id).where(Account.scope == user.scope).order_by(Account.id)
    )
    return dict(
        subjectId=user.id, roles=["owner"], accountIds=list(ids), mode=settings.TRADING_MODE.value
    )


@router.get("/capabilities", operation_id="listCapabilities")
async def list_capabilities(
    provider: str | None = None,
    planId: str | None = None,
    task: str | None = None,
    cursor: str | None = None,
):
    rows = [
        dict(
            provider="UNSPECIFIED",
            planId=None,
            accountType=c["account_type"] or "ANY",
            jurisdiction=c["jurisdiction"],
            mode="LIVE" if c["task"] == "live_trading" else "PAPER",
            task=c["task"],
            status=c["status"],
            lastQualifiedAt=None,
            expiresAt=None,
            constraints=["No qualified provider binding."],
        )
        for c in projection_service.get_capabilities()
    ]
    rows.append(
        dict(
            provider="ALPACA",
            planId=None,
            accountType="TAXABLE",
            jurisdiction="US",
            mode="PAPER",
            task="paper_execution",
            status="UNSUPPORTED",
            lastQualifiedAt=None,
            expiresAt=None,
            constraints=profile_vetoes(),
        )
    )
    rows = [
        r
        for r in rows
        if all(
            v is None or r[k] == v
            for k, v in [("provider", provider), ("planId", planId), ("task", task)]
        )
    ]
    if cursor is not None:
        raise HTTPException(400, {"error": "INVALID_CURSOR"})
    return dict(items=rows, nextCursor=None)


@router.get("/events/stream", operation_id="streamUpdates")
async def stream_updates(user: Owner) -> None:
    raise HTTPException(503, {"error": "SCOPED_EVENT_STREAM_UNAVAILABLE"})
