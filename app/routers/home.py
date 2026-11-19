from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.database import get_db
from app.schemas.home import ActivityEventOut, CapabilityOut, NextMoveOut, SessionOut
from app.services import chat_service, projection_service
from app.config import settings

router = APIRouter(tags=["home"])


@router.get("/home", response_model=NextMoveOut)
async def get_next_move(user: User = Depends(require_auth),
                         db: AsyncSession = Depends(get_db)) -> NextMoveOut:
    data = await projection_service.get_home_next_move(db, user.scope)
    return NextMoveOut(**data)


@router.get("/activity", response_model=list[ActivityEventOut])
async def list_activity(user: User = Depends(require_auth),
                         db: AsyncSession = Depends(get_db)) -> list[ActivityEventOut]:
    events = await chat_service.list_activity(db, user.scope)
    return [ActivityEventOut(id=e.id, event_type=e.event_type, description=e.description,
                              reference_id=e.reference_id, occurred_at=e.occurred_at)
            for e in events]


@router.get("/session", response_model=SessionOut)
async def get_session(user: User = Depends(require_auth)) -> SessionOut:
    """Returns scope and effective mode. No broker detail (BT5/ENTRY-1)."""
    return SessionOut(scope=user.scope, effective_mode=settings.TRADING_MODE.value)  # type: ignore[arg-type]


@router.get("/capabilities", response_model=list[CapabilityOut])
async def list_capabilities() -> list[CapabilityOut]:
    """
    Public endpoint — no auth required (ENTRY-1/U3).
    Returns NO account aliases, balances, orders, or tokens.
    """
    caps = projection_service.get_capabilities()
    return [CapabilityOut(**c) for c in caps]


@router.get("/events/stream")
async def stream_updates(user: User = Depends(require_auth)):
    """SSE stub — returns empty stream."""
    from fastapi.responses import StreamingResponse

    async def event_generator():
        yield "data: {}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")
