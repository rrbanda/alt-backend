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


async def dispatch_intent(
    intent_leg_id: str,
    broker: BrokerPort,
    scope: str,
    *,
    sessions: async_sessionmaker[AsyncSession] = async_session_factory,
) -> None:
    # Allowlist concrete implementations only.  No adapter can self-certify.
    # FakeBroker: test environment only.
    # AlpacaPaper adapter: paper environment only, still gated by profile_vetoes()
    #   which returns E04_PAPER_OBSERVATION_REQUIRED until E04 is recorded.
    from app.brokers import alpaca_paper as _paper
    _is_fake = settings.ENVIRONMENT == "test" and type(broker) is FakeBroker
    _is_alpaca_paper = (
        settings.ENVIRONMENT == "paper"
        and settings.TRADING_MODE.value == "PAPER"
        and broker is _paper
    )
    if not (_is_fake or _is_alpaca_paper):
        tickets.deny("ADAPTER_UNQUALIFIED", 403)
    async with sessions.begin() as db:
        gate = await tickets.locked_gate(db, scope)
        ticket_id = await db.scalar(
            select(TicketLeg.ticket_id).where(TicketLeg.id == intent_leg_id)
        )
        if not ticket_id:
            return
        t = await tickets.get_ticket(db, ticket_id, scope, lock=True)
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
