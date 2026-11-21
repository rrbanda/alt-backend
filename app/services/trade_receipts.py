"""AR-002/003: observation-only projection. Never changes an intent or releases capacity."""

from datetime import UTC, datetime, timedelta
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
    from app.models.protection import ManagedEntry, ProtectionLot

    managed = await db.get(ManagedEntry, leg.id)
    if managed and managed.scope == user.scope:
        p = await db.scalar(select(OrderProjection).where(OrderProjection.leg_id == leg.id))
        if not p:
            return result
        observed = managed.observation
        qty = format(p.confirmed_quantity, "f") if p.confirmed_quantity > 0 else None
        result.update(
            state={
                "INTENT": "PENDING",
                "PARTIAL_FILL": "PARTIAL",
                "ACKNOWLEDGED": "ACKNOWLEDGED",
                "FILLED": "FILLED",
                "CANCELLED": "CANCELLED",
                "REJECTED": "REJECTED",
            }.get(p.status, "UNKNOWN"),
            observedAt=p.updated_at,
            evidenceKind=(
                "BROKER_PAPER" if observed and t.mode == "PAPER" else "LOCAL_DISPATCH_INTENT"
            ),
            brokerOrderId=p.broker_ref,
            verifiedFilledUnits=qty,
            protectionStatus=p.protection_status or "UNCONFIRMED",
            reasonCodes=["POST_FILL_GTC_V1"]
            + ([] if p.protection_status == "CONFIRMED" else ["CHECK_PROTECTION"]),
        )
        stops = (
            await db.scalars(
                select(ProtectionLot).where(
                    ProtectionLot.scope == user.scope, ProtectionLot.leg_id == leg.id
                )
            )
        ).all()
        line.update(
            verifiedFilledUnits=qty, evidenceRefs=[s.native_id for s in stops if s.native_id]
        )
        if p.reconciliation_status:
            result["reasonCodes"].append(p.reconciliation_status)
        if t.broker_balance_terms:
            result["reasonCodes"].append("ALPACA_PAPER_BALANCES_SETTLEMENT_UNKNOWN")
        if managed.state == "EXPIRED_UNSENT":
            result["state"] = "EXPIRED"
        if p.reconciliation_status == "STOP_CLOSED":
            result.update(state="CLOSED", exitReason="STOP")
        if observed and observed.get("auctionOrderId"):
            line["evidenceRefs"].append(observed["auctionOrderId"])
            if p.reconciliation_status == "CLS_CLOSED":
                result.update(state="CLOSED", exitReason="SESSION_20")
        if observed and observed.get("dayOrderId"):
            line["evidenceRefs"].append(observed["dayOrderId"])
            if p.reconciliation_status == "DAY_CLOSED":
                result.update(state="CLOSED", exitReason="DAY_15M")
        if result["protectionStatus"] in {"PARTIAL", "CONFIRMED"} and datetime.now(
            UTC
        ) - p.updated_at > timedelta(seconds=3 * settings.POSTFILL_POLL_SECONDS):
            result["protectionStatus"] = "UNCONFIRMED"
            result["reasonCodes"].append("STOP_OBSERVATION_STALE")
        return result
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
        remote = await alpaca_paper.matched_order(account, leg.id, order.broker_ref)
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
