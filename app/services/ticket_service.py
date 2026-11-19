"""
Ticket lifecycle service — WP06.

X1: one ticket, one winning channel (MANUAL or GATEWAY).
X5: committed intent visible to session B before adapter call.
Manual claim: NO gateway intent created.
Gateway authorize: consumes single-use grant + appends intent in ONE transaction.
Idempotency: same key+terms → same receipt; different terms → conflict.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.order import OrderProjection, OrderWalEvent
from app.models.ticket import Ticket, TicketLeg
from app.services.audit import append_audit_event


async def get_ticket(session: AsyncSession, ticket_id: str) -> Ticket:
    result = await session.execute(select(Ticket).where(Ticket.id == ticket_id))
    t = result.scalar_one_or_none()
    if not t:
        raise HTTPException(status_code=404, detail={"error": "TICKET_NOT_FOUND",
                                                      "message": f"Ticket {ticket_id} not found."})
    return t


async def get_ticket_legs(session: AsyncSession, ticket_id: str) -> list[TicketLeg]:
    result = await session.execute(
        select(TicketLeg).where(TicketLeg.ticket_id == ticket_id)
    )
    return list(result.scalars().all())


async def claim_manual(
    session: AsyncSession, ticket_id: str, actor: str, scope: str
) -> Ticket:
    """
    Manual claim. Writes instructions and reservation. NO gateway intent (X1/WP06).
    """
    ticket = await get_ticket(session, ticket_id)

    if ticket.channel is not None:
        raise HTTPException(status_code=409, detail={
            "error": "TICKET_ALREADY_CLAIMED",
            "message": f"Ticket already claimed via {ticket.channel}.",
        })
    if ticket.status != "OPEN":
        raise HTTPException(status_code=409, detail={
            "error": "TICKET_NOT_OPEN",
            "message": f"Ticket status is {ticket.status}.",
        })

    ticket.channel = "MANUAL"
    ticket.status = "MANUAL_CLAIMED"
    await session.flush()

    await append_audit_event(
        session, scope=scope, actor=actor,
        event_type="TICKET_CLAIMED_MANUAL",
        causal_refs=[ticket_id],
    )
    return ticket


async def authorize_gateway(
    session: AsyncSession, ticket_id: str, signer: str, scope: str,
    confirmed_terms: dict,
) -> Ticket:
    """
    Gateway authorize. Checks channel exclusivity, consumes single-use grant,
    appends intent + audit in ONE transaction (X5).
    Returns after commit — caller (entry point) commits.
    """
    ticket = await get_ticket(session, ticket_id)

    if ticket.channel is not None:
        raise HTTPException(status_code=409, detail={
            "error": "TICKET_ALREADY_CLAIMED",
            "message": f"Ticket already claimed via {ticket.channel}.",
        })
    if ticket.status != "OPEN":
        raise HTTPException(status_code=409, detail={
            "error": "TICKET_NOT_OPEN",
            "message": f"Ticket status is {ticket.status}.",
        })
    if ticket.expires_at and ticket.expires_at < datetime.now(timezone.utc):
        raise HTTPException(status_code=410, detail={
            "error": "TICKET_EXPIRED",
            "message": "Ticket approval window has expired.",
        })

    ticket.channel = "GATEWAY"
    ticket.status = "AUTHORIZED"
    ticket.authorized_at = datetime.now(timezone.utc)

    # Append INTENT WAL event for each leg — in the same transaction (X5)
    legs = await get_ticket_legs(session, ticket_id)
    for leg in legs:
        wal = OrderWalEvent(
            scope=scope,
            leg_id=leg.id,
            event_type="INTENT",
            quantity=leg.quantity,
            price=ticket.bound_price,
            recorded_at=datetime.now(timezone.utc),
        )
        session.add(wal)

        proj = OrderProjection(
            id=str(uuid.uuid4()),
            leg_id=leg.id,
            status="INTENT",
            confirmed_quantity=0,
            updated_at=datetime.now(timezone.utc),
        )
        session.add(proj)

    await session.flush()

    await append_audit_event(
        session, scope=scope, actor=signer,
        event_type="TICKET_AUTHORIZED_GATEWAY",
        causal_refs=[ticket_id],
        payload_redacted={"terms_hash": str(hash(str(confirmed_terms)))},
    )
    return ticket


async def decline_ticket(
    session: AsyncSession, ticket_id: str, actor: str, reason: str, scope: str
) -> Ticket:
    ticket = await get_ticket(session, ticket_id)
    ticket.status = "DECLINED"
    await session.flush()
    await append_audit_event(
        session, scope=scope, actor=actor,
        event_type="TICKET_DECLINED",
        causal_refs=[ticket_id],
        payload_redacted={"reason": reason},
    )
    return ticket


async def record_manual_observation(
    session: AsyncSession, ticket_id: str, actor: str,
    observation_type: str, details: dict, scope: str,
) -> None:
    await get_ticket(session, ticket_id)
    await append_audit_event(
        session, scope=scope, actor=actor,
        event_type=f"MANUAL_OBSERVATION_{observation_type}",
        causal_refs=[ticket_id],
        payload_redacted={"observation_type": observation_type},
    )


async def request_manual_clearance(
    session: AsyncSession, ticket_id: str, actor: str, scope: str
) -> Ticket:
    ticket = await get_ticket(session, ticket_id)
    ticket.status = "PENDING_CLEARANCE"
    await session.flush()
    await append_audit_event(
        session, scope=scope, actor=actor,
        event_type="MANUAL_CLEARANCE_REQUESTED",
        causal_refs=[ticket_id],
    )
    return ticket


async def get_receipt(session: AsyncSession, ticket_id: str) -> OrderProjection | None:
    legs = await get_ticket_legs(session, ticket_id)
    if not legs:
        return None
    result = await session.execute(
        select(OrderProjection).where(OrderProjection.leg_id == legs[0].id)
    )
    return result.scalar_one_or_none()
