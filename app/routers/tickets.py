from typing import Annotated

from fastapi import APIRouter, Depends, Header
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.database import get_db
from app.models.ticket import Ticket
from app.schemas.tickets import (
    AuthorizeIn,
    DeclineIn,
    ManualObsIn,
    RequestClearanceIn,
    RevisionIn,
    TicketResponse,
)
from app.services import ticket_service as service

router = APIRouter(prefix="/tickets", tags=["tickets"])
Owner = Annotated[User, Depends(require_auth)]
Database = Annotated[AsyncSession, Depends(get_db)]
IntentKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)]


def _respond(t, legs) -> TicketResponse:
    return TicketResponse.from_ticket(service.view(t, legs))


@router.get("", response_model=list[TicketResponse])
async def list_tickets(user: Owner, db: Database) -> list[TicketResponse]:
    rows = await db.scalars(service.scoped_tickets(user.scope).order_by(Ticket.created_at.desc()))
    return [_respond(t, await service.get_ticket_legs(db, t.id, user.scope)) for t in rows]


@router.get("/{ticket_id}", response_model=TicketResponse)
async def get_ticket(ticket_id: str, user: Owner, db: Database) -> TicketResponse:
    t = await service.get_ticket(db, ticket_id, user.scope)
    return _respond(t, await service.get_ticket_legs(db, t.id, user.scope))


@router.post("/{ticket_id}/claim-manual", response_model=TicketResponse)
async def claim_manual(
    ticket_id: str, body: RevisionIn, key: IntentKey, user: Owner, db: Database
) -> TicketResponse:
    result = await service.claim(db, ticket_id, user.scope, user.id, key, body)
    await db.commit()
    return TicketResponse.from_ticket(result)


@router.post("/{ticket_id}/authorize", operation_id="authorizeTicket", status_code=202)
async def authorize_ticket(
    ticket_id: str, body: AuthorizeIn, key: IntentKey, user: Owner, db: Database
) -> dict:
    result = await service.claim(db, ticket_id, user.scope, user.id, key, body)
    await db.commit()
    return dict(operationId=result.id,resourceId=result.id,revision=result.revision,state="PENDING",
                receiptUrl=f"/api/v1/tickets/{result.id}/receipt")


@router.post("/{ticket_id}/decline", response_model=TicketResponse)
async def decline_ticket(ticket_id: str, body: DeclineIn, user: Owner, db: Database) -> TicketResponse:
    result = await service.transition(
        db, ticket_id, user.scope, user.id, body.expected_revision, "DECLINED", {"reason": body.reason}
    )
    return TicketResponse.from_ticket(result)


@router.post("/{ticket_id}/manual-observations", response_model=TicketResponse, status_code=202)
async def record_manual_obs(
    ticket_id: str, body: ManualObsIn, user: Owner, db: Database
) -> TicketResponse:
    result = await service.transition(
        db, ticket_id, user.scope, user.id, body.expected_revision, "MANUAL_OBSERVATION", body.model_dump()
    )
    return TicketResponse.from_ticket(result)


@router.post("/{ticket_id}/request-manual-clearance", response_model=TicketResponse, status_code=202)
async def request_clearance(
    ticket_id: str, body: RequestClearanceIn, user: Owner, db: Database
) -> TicketResponse:
    result = await service.transition(
        db, ticket_id, user.scope, user.id, body.expected_revision, "PENDING_CLEARANCE", {"reason": body.reason}
    )
    return TicketResponse.from_ticket(result)


@router.get("/{ticket_id}/receipt", operation_id="getTradeReceipt")
async def get_receipt(ticket_id: str, user: Owner, db: Database) -> dict:
    from app.services.trade_receipts import receipt
    return await receipt(db, user, ticket_id)
