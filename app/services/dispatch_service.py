"""BT1. A durable attempt is never reclaimed, even after a crash before send."""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.brokers.fake import FakeBroker
from app.brokers.port import BrokerPort, LimitWithStop
from app.config import settings
from app.database import async_session_factory
from app.models.order import OrderProjection, OrderWalEvent
from app.models.ticket import TicketClaim, TicketLeg
from app.services import ticket_service as tickets
from app.services.strategy_execution_policy import ProtectedEntry


async def dispatch_intent(
    intent_leg_id: str,
    broker: BrokerPort,
    scope: str,
    *,
    sessions: async_sessionmaker[AsyncSession] = async_session_factory,
) -> None:
    # Allowlist a concrete offline implementation only. No adapter can self-certify.
    if settings.ENVIRONMENT != "test" or type(broker) is not FakeBroker:
        tickets.deny("ADAPTER_UNQUALIFIED", 403)
    async with sessions.begin() as db:
        gate = await tickets.locked_gate(db, scope)
        ticket_id = await db.scalar(
            select(TicketLeg.ticket_id).where(TicketLeg.id == intent_leg_id)
        )
        if not ticket_id:
            return
        t = await tickets.get_ticket(db, ticket_id, scope, lock=True)
        if t.protection_policy:
            tickets.deny("MANAGED_GATEWAY_REQUIRED", 403)
        legs = await tickets.get_ticket_legs(db, t.id, scope, lock=True)
        proj = await db.scalar(
            select(OrderProjection).where(OrderProjection.leg_id == intent_leg_id).with_for_update()
        )
        if not proj or proj.status != "INTENT":
            return
        if gate != "OPEN":
            tickets.deny("TRADING_GATE_CLOSED", 403)
        claim = await db.get(TicketClaim, ticket_id)
        if (
            not claim
            or claim.scope != scope
            or claim.channel != "GATEWAY"
            or t.status != "AUTHORIZED"
            or t.channel != "GATEWAY"
        ):
            tickets.deny("NO_GATEWAY_AUTHORITY")
        manifest = await tickets.checked_manifest(db, t, legs)
        if claim.manifest != manifest.decode():
            tickets.deny("MANIFEST_CHANGED")
        if claim.enrolled_key_id is None:
            from app.services.grant_budget import verify_charge

            a = await verify_charge(db, t, legs[0])
            if (
                not a
                or a.actor != claim.actor
                or claim.command_key != f"scheduled:{t.id}"
                or claim.signature_hex != a.signed_grant["signature"]
            ):
                tickets.deny("BOUNDED_GRANT_REQUIRED", 403)
        else:
            await tickets.verify_signer(
                db, claim.actor, scope, claim.enrolled_key_id, claim.signature_hex, manifest
            )
        leg = legs[0]
        history = (
            await db.scalars(select(OrderWalEvent).where(OrderWalEvent.leg_id == leg.id))
        ).all()
        if (
            len(history) != 1
            or history[0].event_type != "INTENT"
            or history[0].scope != scope
            or history[0].quantity != leg.quantity
            or history[0].price != t.bound_price
        ):
            tickets.deny("INTENT_ALREADY_ATTEMPTED_OR_INVALID")
        if not (leg.broker_account_ref and t.entry_tif and t.stop_tif and t.manifest_digest):
            tickets.deny("TICKET_BINDINGS_MISSING")
        # Apply the same order form used by the strategy before committing any
        # dispatch attempt. An adapter cannot silently change signed lifetimes.
        try:
            ProtectedEntry(t.bound_price, t.stop_price, t.entry_tif, t.stop_tif)
        except ValueError:
            tickets.deny("ORDER_TERMS_OUTSIDE_STRATEGY")
        order = LimitWithStop(
            leg.id,
            scope,
            leg.account_id,
            leg.broker_account_ref,
            t.instrument_id,
            leg.side,
            leg.quantity,
            t.bound_price,
            t.stop_price,
            t.entry_tif,
            t.stop_tif,
            t.manifest_digest,
        )
        db.add(OrderWalEvent(scope=scope, leg_id=leg.id, event_type="DISPATCH_STARTED"))
        # Crashing after this commit (even before send) leaves an honest UNKNOWN.
        proj.status = "UNKNOWN"
        proj.updated_at = datetime.now(UTC)

    # No DB transaction held. Cannot reach this line on failed/uncertain commit.
    try:
        ref = broker.submit_order(order)
    except Exception:
        ref = None
    async with sessions.begin() as db:
        # WAL insert will need the leg's FK lock. Take it before the projection
        # lock, in the same order as a competing dispatch worker.
        await db.scalar(
            select(TicketLeg.id)
            .where(TicketLeg.id == intent_leg_id)
            .with_for_update(read=True, key_share=True)
        )
        proj = await db.scalar(
            select(OrderProjection).where(OrderProjection.leg_id == intent_leg_id).with_for_update()
        )
        db.add(
            OrderWalEvent(
                scope=scope,
                leg_id=intent_leg_id,
                event_type="ACK" if ref else "UNKNOWN",
                broker_ref=ref,
            )
        )
        if proj and proj.status == "UNKNOWN" and ref:
            proj.status, proj.broker_ref = "ACKNOWLEDGED", ref
            proj.updated_at = datetime.now(UTC)
