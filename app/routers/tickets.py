from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Header
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.database import get_db
from app.models.order import OrderProjection
from app.models.ticket import Ticket
from app.schemas.tickets import (
    AuthorizeIn,
    DeclineIn,
    ManualObsIn,
    ReceiptOut,
    RequestClearanceIn,
    RevisionIn,
    TicketOut,
)
from app.services import ticket_service as service

router = APIRouter(prefix="/tickets", tags=["tickets"])
Owner = Annotated[User, Depends(require_auth)]
Database = Annotated[AsyncSession, Depends(get_db)]
IntentKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)]


@router.get("", response_model=list[TicketOut])
async def list_tickets(user: Owner, db: Database) -> list[TicketOut]:
    rows = await db.scalars(service.scoped_tickets(user.scope).order_by(Ticket.created_at.desc()))
    return [service.view(t, await service.get_ticket_legs(db, t.id, user.scope)) for t in rows]


@router.get("/{ticket_id}", response_model=TicketOut)
async def get_ticket(ticket_id: str, user: Owner, db: Database) -> TicketOut:
    t = await service.get_ticket(db, ticket_id, user.scope)
    return service.view(t, await service.get_ticket_legs(db, t.id, user.scope))


@router.post("/{ticket_id}/claim-manual", response_model=TicketOut)
async def claim_manual(
    ticket_id: str, body: RevisionIn, key: IntentKey, user: Owner, db: Database
) -> TicketOut:
    result = await service.claim(db, ticket_id, user.scope, user.id, key, body)
    await db.commit()
    return result


@router.post("/{ticket_id}/authorize", response_model=TicketOut, status_code=202)
async def authorize_ticket(
    ticket_id: str, body: AuthorizeIn, key: IntentKey, user: Owner, db: Database
) -> TicketOut:
    result = await service.claim(db, ticket_id, user.scope, user.id, key, body)
    await db.commit()
    return result


@router.post("/{ticket_id}/decline", response_model=TicketOut)
async def decline_ticket(ticket_id: str, body: DeclineIn, user: Owner, db: Database) -> TicketOut:
    return await service.transition(
        db,
        ticket_id,
        user.scope,
        user.id,
        body.expected_revision,
        "DECLINED",
        {"reason": body.reason},
    )


@router.post("/{ticket_id}/manual-observations", response_model=TicketOut, status_code=202)
async def record_manual_obs(
    ticket_id: str, body: ManualObsIn, user: Owner, db: Database
) -> TicketOut:
    return await service.transition(
        db,
        ticket_id,
        user.scope,
        user.id,
        body.expected_revision,
        "MANUAL_OBSERVATION",
        body.model_dump(),
    )


@router.post("/{ticket_id}/request-manual-clearance", response_model=TicketOut, status_code=202)
async def request_clearance(
    ticket_id: str, body: RequestClearanceIn, user: Owner, db: Database
) -> TicketOut:
    return await service.transition(
        db,
        ticket_id,
        user.scope,
        user.id,
        body.expected_revision,
        "PENDING_CLEARANCE",
        {"reason": body.reason},
    )


@router.get("/{ticket_id}/receipt", response_model=ReceiptOut)
async def get_receipt(ticket_id: str, user: Owner, db: Database) -> ReceiptOut:
    await service.get_ticket(db, ticket_id, user.scope)
    legs = await service.get_ticket_legs(db, ticket_id, user.scope)
    if len(legs) > 1:
        service.deny("MULTILEG_RECEIPT_UNAVAILABLE", 503)
    p = await db.scalar(
        select(OrderProjection).where(OrderProjection.leg_id.in_([leg.id for leg in legs]))
    )
    if not p:
        return ReceiptOut(
            ticket_id=ticket_id, status="AWAITING_EVIDENCE", recorded_at=datetime.now(UTC)
        )
    return ReceiptOut.model_validate(
        {
            "ticket_id": ticket_id,
            "status": p.status,
            "confirmed_quantity": (
                p.confirmed_quantity
                if p.confirmed_quantity > 0 or p.status in {"FILLED", "REJECTED"}
                else None
            ),
            "broker_ref": p.broker_ref,
            "protection_status": p.protection_status,
            "recorded_at": p.updated_at,
        }
    )
