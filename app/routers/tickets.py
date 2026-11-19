from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.database import get_db
from app.models.ticket import Ticket
from app.schemas.tickets import (
    AuthorizeIn, ClaimManualIn, DeclineIn, ManualObsIn,
    ReceiptOut, RequestClearanceIn, TicketLegOut, TicketOut,
)
from app.services import ticket_service

router = APIRouter(prefix="/tickets", tags=["tickets"])


def _to_out(t: Ticket, legs: list) -> TicketOut:
    return TicketOut(
        id=t.id, scope=t.scope, instrument_id=t.instrument_id,
        display_ticker=t.display_ticker, channel=t.channel,  # type: ignore[arg-type]
        status=t.status,  # type: ignore[arg-type]
        bound_price=t.bound_price, stop_price=t.stop_price,
        proposed_shares=t.proposed_shares,
        authorized_at=t.authorized_at, expires_at=t.expires_at, created_at=t.created_at,
        legs=[TicketLegOut(id=l.id, account_id=l.account_id,
                           side=l.side, quantity=l.quantity) for l in legs],  # type: ignore[arg-type]
    )


@router.get("", response_model=list[TicketOut])
async def list_tickets(user: User = Depends(require_auth),
                        db: AsyncSession = Depends(get_db)) -> list[TicketOut]:
    result = await db.execute(
        select(Ticket).where(Ticket.scope == user.scope).order_by(Ticket.created_at.desc())
    )
    tickets = result.scalars().all()
    out = []
    for t in tickets:
        legs = await ticket_service.get_ticket_legs(db, t.id)
        out.append(_to_out(t, legs))
    return out


@router.get("/{ticket_id}", response_model=TicketOut)
async def get_ticket(ticket_id: str, user: User = Depends(require_auth),
                      db: AsyncSession = Depends(get_db)) -> TicketOut:
    t = await ticket_service.get_ticket(db, ticket_id)
    legs = await ticket_service.get_ticket_legs(db, ticket_id)
    return _to_out(t, legs)


@router.post("/{ticket_id}/claim-manual", response_model=TicketOut)
async def claim_manual(ticket_id: str, body: ClaimManualIn,
                        user: User = Depends(require_auth),
                        db: AsyncSession = Depends(get_db)) -> TicketOut:
    t = await ticket_service.claim_manual(db, ticket_id, body.actor, user.scope)
    legs = await ticket_service.get_ticket_legs(db, ticket_id)
    return _to_out(t, legs)


@router.post("/{ticket_id}/authorize", response_model=TicketOut)
async def authorize_ticket(ticket_id: str, body: AuthorizeIn,
                            user: User = Depends(require_auth),
                            db: AsyncSession = Depends(get_db)) -> TicketOut:
    t = await ticket_service.authorize_gateway(
        db, ticket_id, body.signer, user.scope, body.confirmed_terms
    )
    legs = await ticket_service.get_ticket_legs(db, ticket_id)
    return _to_out(t, legs)


@router.post("/{ticket_id}/decline", response_model=TicketOut)
async def decline_ticket(ticket_id: str, body: DeclineIn,
                          user: User = Depends(require_auth),
                          db: AsyncSession = Depends(get_db)) -> TicketOut:
    t = await ticket_service.decline_ticket(db, ticket_id, body.actor, body.reason, user.scope)
    legs = await ticket_service.get_ticket_legs(db, ticket_id)
    return _to_out(t, legs)


@router.post("/{ticket_id}/manual-observations", response_model=dict)
async def record_manual_obs(ticket_id: str, body: ManualObsIn,
                             user: User = Depends(require_auth),
                             db: AsyncSession = Depends(get_db)) -> dict:
    await ticket_service.record_manual_observation(
        db, ticket_id, body.actor, body.observation_type, body.details, user.scope
    )
    return {"ticket_id": ticket_id, "status": "RECORDED"}


@router.post("/{ticket_id}/request-manual-clearance", response_model=TicketOut)
async def request_clearance(ticket_id: str, body: RequestClearanceIn,
                             user: User = Depends(require_auth),
                             db: AsyncSession = Depends(get_db)) -> TicketOut:
    t = await ticket_service.request_manual_clearance(db, ticket_id, body.actor, user.scope)
    legs = await ticket_service.get_ticket_legs(db, ticket_id)
    return _to_out(t, legs)


@router.get("/{ticket_id}/receipt", response_model=ReceiptOut)
async def get_receipt(ticket_id: str, user: User = Depends(require_auth),
                       db: AsyncSession = Depends(get_db)) -> ReceiptOut:
    from datetime import datetime, timezone
    proj = await ticket_service.get_receipt(db, ticket_id)
    if not proj:
        return ReceiptOut(
            ticket_id=ticket_id, status="AWAITING_EVIDENCE",
            recorded_at=datetime.now(timezone.utc),
        )
    return ReceiptOut(
        ticket_id=ticket_id, status=proj.status,  # type: ignore[arg-type]
        confirmed_quantity=proj.confirmed_quantity,
        broker_ref=proj.broker_ref, protection_status=proj.protection_status,
        recorded_at=proj.updated_at,
    )
