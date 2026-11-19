"""AR-002/003: observation-only projection. Never changes an intent or releases capacity."""

from decimal import Decimal
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import select

from app.brokers import alpaca_paper
from app.config import settings
from app.models.account import Account
from app.models.order import OrderProjection
from app.models.risk import Reservation
from app.services import ticket_service
from app.services.fill_evidence import observed_fills, stop_coverage


async def receipt(db, user, ticket_id):
    t = await ticket_service.get_ticket(db, ticket_id, user.scope)
    legs = await ticket_service.get_ticket_legs(db, t.id, user.scope)
    if len(legs) > 1:
        raise HTTPException(503, {"error": "MULTILEG_RECEIPT_UNAVAILABLE"})
    reserves = (
        await db.scalars(
            select(Reservation.status).where(
                Reservation.scope == user.scope, Reservation.ticket_id == t.id
            )
        )
    ).all()
    reserve = "RETAINED" if "ACTIVE" in reserves else "RELEASED" if reserves else "NONE"
    state = {
        "OPEN": "NO_ORDER",
        "DECLINED": "DECLINED",
        "EXPIRED": "EXPIRED",
        "MANUAL_CLAIMED": "MANUAL_CLAIMED",
        "PENDING_CLEARANCE": "AWAITING_CLEARANCE",
    }.get(t.status, "UNKNOWN")
    result = dict(
        decisionId=t.id,
        revision=t.revision,
        channel=t.channel,
        mode=settings.TRADING_MODE.value,
        observedAt=t.authorized_at or t.created_at,
        state=state,
        evidenceKind="NONE",
        reasonCodes=[],
        reservationStatus=reserve,
        brokerOrderId=None,
        verifiedFilledUnits=None,
        protectionStatus="UNCONFIRMED",
        allowedActions=[],
        legs=[],
    )
    if not legs:
        return result
    leg = legs[0]
    line = dict(
        legId=leg.id,
        requestedUnits=format(leg.quantity, "f"),
        verifiedFilledUnits=None,
        evidenceRefs=[],
    )
    result["legs"].append(line)
    order = await db.scalar(select(OrderProjection).where(OrderProjection.leg_id == leg.id))
    if order is None:
        return result
    result.update(
        evidenceKind="LOCAL_DISPATCH_INTENT",
        state="PENDING" if order.status == "INTENT" else "UNKNOWN",
        observedAt=order.updated_at,
        reasonCodes=["BROKER_OUTCOME_UNCONFIRMED"],
    )
    if (
        t.mode != "PAPER"
        or settings.TRADING_MODE != "PAPER"
        or t.channel != "GATEWAY"
        or order.status == "INTENT"
    ):
        return result
    account = await db.get(Account, leg.account_id)
    if (
        not account
        or account.broker_account_ref != leg.broker_account_ref
        or account.scope != user.scope
    ):
        return result
    try:
        await alpaca_paper.verify_account(account)
        orders = await alpaca_paper.recent_orders()
        matches = [
            o
            for o in orders.values()
            if o.get("client_order_id") == leg.id
            and (not order.broker_ref or o["id"] == order.broker_ref)
        ]
        if len(matches) != 1:
            return result
        remote = matches[0]
        obs = alpaca_paper.order_observation(
            remote,
            SimpleNamespace(
                instrumentId=t.instrument_id,
                legId=leg.id,
                requestedUnits=str(leg.quantity),
                role="ENTRY" if leg.side == "BUY" else "EXIT",
            ),
        )
    except HTTPException:
        return result
    amount = obs["filledUnits"]
    result.update(
        state=obs["status"],
        brokerOrderId=remote["id"],
        observedAt=obs["observedAt"],
        evidenceKind="BROKER_PAPER",
        verifiedFilledUnits=amount,
        reasonCodes=["PROTECTION_UNVERIFIED"],
    )
    line.update(verifiedFilledUnits=amount, evidenceRefs=[remote["id"]])
    if amount is not None and Decimal(amount) > 0:
        try:
            activities = await alpaca_paper.read(
                "/account/activities/FILL",
                {"page_size": settings.ALPACA_FILL_PAGE_SIZE, "direction": "desc"},
                shape=list,
            )
            qty, price, refs, gap = observed_fills(remote, activities)
        except HTTPException:
            qty, price, refs, gap = None, None, [], "FILL_ACTIVITIES_UNAVAILABLE"
        if gap:
            result["reasonCodes"].append(gap)
            result["state"] = "UNKNOWN"
        result["verifiedFilledUnits"] = qty
        line.update(
            verifiedFilledUnits=qty, averageFillPriceUsd=price, evidenceRefs=[remote["id"], *refs]
        )
        if qty is not None and leg.side == "BUY":
            try:
                positions = await alpaca_paper.read("/positions", shape=list)
                status, reason = stop_coverage(remote, positions, t, qty)
            except HTTPException:
                status, reason = "UNCONFIRMED", "POSITION_OBSERVATION_UNAVAILABLE"
            result.update(protectionStatus=status, reasonCodes=[reason])
    return result
