from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.config import settings
from app.database import get_db
from app.models.account import Account
from app.models.order import OrderProjection
from app.models.ticket import Ticket, TicketLeg
from app.schemas.orders import OrderOut, OrderPage
from app.services.account_service import require_account

router = APIRouter(tags=["orders"])


def scoped_orders(scope: str):
    return (select(OrderProjection, TicketLeg, Ticket)
            .join(TicketLeg, TicketLeg.id == OrderProjection.leg_id)
            .join(Ticket, Ticket.id == TicketLeg.ticket_id)
            .join(Account, Account.id == TicketLeg.account_id)
            .where(Ticket.scope == scope, Account.scope == scope))


def observation(projection, leg, ticket) -> OrderOut:
    status = {"INTENT": "PENDING", "DISPATCHED": "UNKNOWN", "PARTIAL_FILL": "PARTIAL"}.get(
        projection.status, projection.status)
    qty = projection.confirmed_quantity
    # A DB default of zero is not an execution observation, particularly during an outage.
    verified = qty if qty > 0 or status in {"FILLED", "REJECTED"} else None
    return OrderOut(orderId=projection.id, ticketId=ticket.id, legId=leg.id,
                    instrumentId=ticket.instrument_id, role="ENTRY" if leg.side == "BUY" else "EXIT",
                    status=status, requestedUnits=format(leg.quantity, "f"),
                    filledUnits=format(verified, "f") if verified is not None else None,
                    remainingUnits=format(leg.quantity - verified, "f") if verified is not None else None,
                    brokerOrderId=projection.broker_ref, observedAt=projection.updated_at)


@router.get("/orders", response_model=OrderPage, operation_id="listOrders")
async def list_orders(account_id: str = Query(alias="accountId"), cursor: str | None = None,
                      user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)):
    await require_account(db, account_id, user.scope)
    query = scoped_orders(user.scope).where(TicketLeg.account_id == account_id)
    if cursor is not None:
        if not (await db.execute(query.where(OrderProjection.id == cursor))).first():
            raise HTTPException(400, {"error": "INVALID_CURSOR"})
        query = query.where(OrderProjection.id > cursor)
    rows = (await db.execute(query.order_by(OrderProjection.id).limit(101))).all()
    return OrderPage(accountId=account_id, mode=settings.TRADING_MODE.value, coverage="PARTIAL",
                     observedAt=datetime.now(UTC), items=[observation(*r) for r in rows[:100]],
                     nextCursor=rows[99][0].id if len(rows) > 100 else None)


@router.get("/orders/{order_id}", response_model=OrderOut, operation_id="getOrder")
async def get_order(order_id: str, user: User = Depends(require_auth),
                    db: AsyncSession = Depends(get_db)):
    row = (await db.execute(scoped_orders(user.scope).where(OrderProjection.id == order_id))).one_or_none()
    if row is None:
        raise HTTPException(404, {"error": "ORDER_NOT_FOUND"})
    return observation(*row)


@router.get("/positions", operation_id="listPositions")
async def list_positions(user: User = Depends(require_auth)):
    raise HTTPException(503, {"error": "POSITION_COVERAGE_UNAVAILABLE"})


@router.post("/positions/{position_id}/exit-reviews", operation_id="prepareExitReview")
async def prepare_exit_review(position_id: str, user: User = Depends(require_auth)):
    raise HTTPException(503, {"error": "EXIT_ARBITRATION_UNQUALIFIED"})
