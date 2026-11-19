"""
Dispatch worker — WP06.

X5/BT1: DISPATCH_STARTED committed (new session) BEFORE adapter call.
Crash after DISPATCH_STARTED → UNKNOWN. Never redispatch on lease expiry.
Recovery: reads native orders, matches fills, appends receipt.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.brokers.port import BrokerPort
from app.database import async_session_factory
from app.models.order import OrderProjection, OrderWalEvent
from app.models.ticket import Ticket, TicketLeg


async def dispatch_intent(
    intent_leg_id: str,
    broker: BrokerPort,
    scope: str,
) -> None:
    """
    Dispatch one leg intent.

    Opens a NEW session (independent of route session), commits DISPATCH_STARTED,
    then calls broker outside any DB transaction (X5).
    A failed local commit produces zero broker I/O.
    """
    # Step 1: Commit DISPATCH_STARTED in an independent session (X5)
    async with async_session_factory() as dispatch_session:
        # Fetch the leg and projection
        leg_result = await dispatch_session.execute(
            select(TicketLeg).where(TicketLeg.id == intent_leg_id)
        )
        leg = leg_result.scalar_one_or_none()
        if not leg:
            return

        proj_result = await dispatch_session.execute(
            select(OrderProjection).where(OrderProjection.leg_id == intent_leg_id)
        )
        proj = proj_result.scalar_one_or_none()
        if not proj or proj.status != "INTENT":
            return

        # Fetch ticket for instrument details
        from app.models.ticket import Ticket as T
        ticket_result = await dispatch_session.execute(
            select(T).where(T.id == leg.ticket_id)
        )
        ticket = ticket_result.scalar_one_or_none()
        if not ticket:
            return

        # Append DISPATCH_STARTED WAL — commit this BEFORE broker call (X5)
        wal_started = OrderWalEvent(
            scope=scope,
            leg_id=intent_leg_id,
            event_type="DISPATCH_STARTED",
            recorded_at=datetime.now(timezone.utc),
        )
        dispatch_session.add(wal_started)
        proj.status = "DISPATCHED"
        proj.updated_at = datetime.now(timezone.utc)

        await dispatch_session.commit()  # Known successful commit before broker I/O

    # Step 2: Call broker OUTSIDE any DB transaction
    broker_ref: str | None = None
    try:
        broker_ref = broker.submit_order(
            leg_id=intent_leg_id,
            instrument_id=ticket.instrument_id,
            side="BUY",
            quantity=leg.quantity,
            limit_price=ticket.bound_price,
        )
    except Exception:
        # Crash / timeout after DISPATCH_STARTED: status is UNKNOWN (BT1)
        async with async_session_factory() as err_session:
            proj_r = await err_session.execute(
                select(OrderProjection).where(OrderProjection.leg_id == intent_leg_id)
            )
            p = proj_r.scalar_one_or_none()
            if p:
                p.status = "UNKNOWN"
                p.updated_at = datetime.now(timezone.utc)
            wal_unknown = OrderWalEvent(
                scope=scope,
                leg_id=intent_leg_id,
                event_type="UNKNOWN",
                recorded_at=datetime.now(timezone.utc),
            )
            err_session.add(wal_unknown)
            await err_session.commit()
        return

    # Step 3: Record broker acknowledgment in a new transaction
    async with async_session_factory() as ack_session:
        proj_r = await ack_session.execute(
            select(OrderProjection).where(OrderProjection.leg_id == intent_leg_id)
        )
        p = proj_r.scalar_one_or_none()
        if p:
            p.broker_ref = broker_ref
            p.updated_at = datetime.now(timezone.utc)

        wal_ack = OrderWalEvent(
            scope=scope,
            leg_id=intent_leg_id,
            event_type="FILL",
            broker_ref=broker_ref,
            recorded_at=datetime.now(timezone.utc),
        )
        ack_session.add(wal_ack)
        await ack_session.commit()
