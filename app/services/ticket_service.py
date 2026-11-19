"""Scoped ticket review/claims. Only the isolated offline test profile is eligible."""

from datetime import UTC, datetime
from decimal import Decimal, localcontext
from hashlib import sha256
from typing import Any, NoReturn
from uuid import uuid4

import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import HTTPException
from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.account import Account
from app.models.book_snapshot import BookSnapshot
from app.models.gate import TradingGate
from app.models.mandate import Mandate
from app.models.order import OrderProjection, OrderWalEvent
from app.models.risk import Reservation, RiskSnapshot
from app.models.strategy import ScanRun, Signal, Strategy
from app.models.ticket import EnrolledSigner, Ticket, TicketClaim, TicketLeg
from app.schemas.tickets import AuthorizeIn, RevisionIn, TicketLegOut, TicketOut
from app.services.audit import append_audit_event


def deny(code: str, status: int = 409) -> NoReturn:
    raise HTTPException(status, {"error": code, "message": code.replace("_", " ").capitalize()})


def scoped_tickets(scope: str) -> Select[Ticket]:
    foreign_leg = (
        select(TicketLeg.id)
        .join(Account)
        .where(TicketLeg.ticket_id == Ticket.id, Account.scope != scope)
        .exists()
    )
    return select(Ticket).where(Ticket.scope == scope, ~foreign_leg)


async def get_ticket(db: AsyncSession, ticket_id: str, scope: str, *, lock: bool = False) -> Ticket:
    stmt = scoped_tickets(scope).where(Ticket.id == ticket_id)
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    ticket = await db.scalar(stmt)
    if ticket is None:
        deny("TICKET_NOT_FOUND", 404)
    return ticket


async def get_ticket_legs(
    db: AsyncSession, ticket_id: str, scope: str, *, lock: bool = False
) -> list[TicketLeg]:
    stmt = (
        select(TicketLeg)
        .join(Account)
        .join(Ticket, Ticket.id == TicketLeg.ticket_id)
        .where(Ticket.id == ticket_id, Ticket.scope == scope, Account.scope == scope)
        .order_by(TicketLeg.id)
    )
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return list(await db.scalars(stmt))


def view(t: Ticket, legs: list[TicketLeg]) -> TicketOut:
    fields = {
        k: getattr(t, k) for k in TicketOut.model_fields if k not in {"legs", "canonical_manifest"}
    }
    fields["canonical_manifest"] = canonical_manifest(t, legs).decode()
    return TicketOut(
        **fields, legs=[TicketLegOut.model_validate(leg, from_attributes=True) for leg in legs]
    )


def _decimal(x: Decimal) -> str:
    # Avoid Decimal.normalize() which rounds to the current context precision.
    integer, _, fraction = format(x, "f").partition(".")
    return (integer + "." + fraction.rstrip("0")).rstrip(".")


def _utc(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat(timespec="microseconds") if value else None


def canonical_manifest(t: Ticket, legs: list[TicketLeg]) -> bytes:
    return rfc8785.dumps(
        {
            "profile": "offline-limit-stop-v1",
            "ticket": t.id,
            "scope": t.scope,
            "mode": t.mode,
            "revision": t.revision,
            "signal": t.signal_id,
            "strategy": t.strategy_version,
            "source": t.source_revision,
            "mandate": t.mandate_revision,
            "snapshot": t.snapshot_revision,
            "risk": t.risk_snapshot_id,
            "policy": t.policy_version,
            "instrument": t.instrument_id,
            "ticker": t.display_ticker,
            "parentType": "LIMIT",
            "childType": "STOP",
            "entryTif": t.entry_tif,
            "stopTif": t.stop_tif,
            "limit": _decimal(t.bound_price),
            "stop": _decimal(t.stop_price),
            "shares": _decimal(t.proposed_shares),
            "expires": _utc(t.expires_at),
            "issued": _utc(t.created_at),
            "evidenceAt": _utc(t.evidence_at),
            "evidenceExpires": _utc(t.evidence_expires_at),
            "legs": [
                {
                    "id": leg.id,
                    "account": leg.account_id,
                    "nativeAccount": leg.broker_account_ref,
                    "side": leg.side,
                    "units": _decimal(leg.quantity),
                }
                for leg in sorted(legs, key=lambda item: item.id)
            ],
        }
    )


async def locked_gate(db: AsyncSession, scope: str) -> str | None:
    if not settings.INSTALLATION_ID or scope != settings.gate_scope:
        deny("INVALID_SCOPE", 403)
    return await db.scalar(
        select(TradingGate.gate_status)
        .where(
            TradingGate.installation_id == settings.INSTALLATION_ID,
            TradingGate.environment == settings.ENVIRONMENT,
        )
        .with_for_update()
    )


async def checked_manifest(db: AsyncSession, t: Ticket, legs: list[TicketLeg]) -> bytes:
    """Q1/Q2/Q5: no external paper or live qualification. Test issuer must pre-reserve."""
    allowed_modes = {"TEST", "PAPER"} if settings.ENVIRONMENT == "paper" else {"TEST"}
    if settings.TRADING_MODE != "PAPER" or settings.ENVIRONMENT not in {"test", "paper"} or t.mode not in allowed_modes:
        deny("EXECUTION_PROFILE_UNQUALIFIED", 403)
    if len(legs) != 1 or not all(
        (
            t.manifest_digest,
            t.policy_version,
            t.strategy_version,
            t.source_revision,
            t.mandate_revision,
            t.snapshot_revision,
            t.risk_snapshot_id,
            t.signal_id,
        )
    ):
        deny("TICKET_BINDINGS_MISSING")
    leg = legs[0]
    if (
        not leg.broker_account_ref
        # This profile is a long entry only. A SELL exit needs owned-unit and
        # competing-stop evidence plus its own profile, never a short entry.
        or leg.side != "BUY"
        or leg.quantity != t.proposed_shares
        or leg.quantity <= 0
        or leg.quantity != leg.quantity.to_integral_value()
        or min(t.stop_price, t.bound_price) <= 0
        or t.stop_price >= t.bound_price
        or t.entry_tif not in {"DAY", "GTC"}
        or t.stop_tif not in {"DAY", "GTC"}
    ):
        deny("INVALID_ORDER_TERMS")
    manifest = canonical_manifest(t, legs)
    if sha256(manifest).hexdigest() != t.manifest_digest:
        deny("MANIFEST_CHANGED")

    now = datetime.now(UTC)
    if (
        not t.evidence_at
        or not t.evidence_expires_at
        or not t.evidence_at <= now < t.evidence_expires_at
    ):
        deny("TICKET_OR_EVIDENCE_EXPIRED")
    account = await db.scalar(
        select(Account.id).where(
            Account.scope == t.scope,
            Account.id == leg.account_id,
            Account.broker_account_ref == leg.broker_account_ref,
            Account.type != "PLAN_401K",
            Account.disconnected_at.is_(None),
            Account.sync_status == "SYNCED",
        )
    )
    latest_risk = await db.scalar(
        select(RiskSnapshot)
        .where(RiskSnapshot.scope == t.scope,
               (RiskSnapshot.funded_account_id==leg.account_id) | RiskSnapshot.funded_account_id.is_(None))
        .order_by(RiskSnapshot.as_of_utc.desc(), RiskSnapshot.id.desc())
        .limit(1)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    mandate = await db.scalar(select(func.max(Mandate.revision)).where(Mandate.scope == t.scope))
    book = await db.scalar(
        select(BookSnapshot.id)
        .where(
            BookSnapshot.scope == t.scope,
            BookSnapshot.account_id == leg.account_id,
            BookSnapshot.superseded_by.is_(None),
        )
        .order_by(BookSnapshot.effective_utc.desc(), BookSnapshot.id.desc())
        .limit(1)
    )
    verified_book = await db.scalar(
        select(BookSnapshot.id)
        .where(
            BookSnapshot.id == book,
            BookSnapshot.snapshot_type == "FULL",
            BookSnapshot.matched.is_(True),
            BookSnapshot.as_of_utc.between(t.evidence_at, now),
        )
        .with_for_update(read=True)
    )
    signal = await db.scalar(
        select(Signal.id)
        .join(ScanRun)
        .join(Strategy)
        .where(
            Signal.id == t.signal_id,
            Signal.instrument_id == t.instrument_id,
            Signal.eligibility_status == "ELIGIBLE",
            Signal.proposed_bound == t.bound_price,
            Signal.stop_price == t.stop_price,
            ScanRun.scope == t.scope,
            ScanRun.id == t.source_revision,
            ScanRun.status == "COMPLETED",
            ScanRun.stale.is_(False),
            ScanRun.completed_at.between(t.evidence_at, now),
            Strategy.version == t.strategy_version,
            Strategy.status == "PAPER_ELIGIBLE",
        )
        .with_for_update(read=True)
    )
    reserve = (
        await db.scalars(
            select(Reservation)
            .where(
                Reservation.scope == t.scope,
                Reservation.ticket_id == t.id,
                Reservation.status == "ACTIVE",
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).all()
    with localcontext() as ctx:
        ctx.prec = 80
        notional = t.bound_price * leg.quantity
    if (
        not account
        or not latest_risk
        or latest_risk.id != t.risk_snapshot_id
        or not t.evidence_at <= latest_risk.as_of_utc <= now
        or mandate != t.mandate_revision
        or verified_book != t.snapshot_revision
        or not signal
        or len(reserve) != 1
        or reserve[0].leg_id != leg.id
        or reserve[0].account_id != leg.account_id
        or reserve[0].reserved_shares != leg.quantity
        or reserve[0].reserved_usd != notional
    ):
        deny("EVIDENCE_OR_RESERVATION_CHANGED")
    now = datetime.now(UTC)
    if (
        not t.expires_at
        or now >= t.expires_at
        or not t.evidence_at
        or not t.evidence_expires_at
        or not t.evidence_at <= now < t.evidence_expires_at
    ):
        deny("TICKET_OR_EVIDENCE_EXPIRED")
    return manifest


async def verify_signer(
    db: AsyncSession,
    actor: str,
    scope: str,
    key_id: str | None,
    signature: str | None,
    manifest: bytes,
) -> None:
    key = await db.scalar(
        select(EnrolledSigner.public_key_hex)
        .where(
            EnrolledSigner.key_id == key_id,
            EnrolledSigner.scope == scope,
            EnrolledSigner.actor == actor,
            EnrolledSigner.expires_at > datetime.now(UTC),
            EnrolledSigner.revoked.is_(False),
        )
        .with_for_update()
    )
    if not key or not signature:
        deny("SIGNER_NOT_ENROLLED", 403)
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(key)).verify(
            bytes.fromhex(signature), manifest
        )
    except (ValueError, InvalidSignature):
        deny("INVALID_SIGNATURE", 403)


async def claim(
    db: AsyncSession,
    ticket_id: str,
    scope: str,
    actor: str,
    key: str,
    command: RevisionIn | AuthorizeIn,
) -> TicketOut:
    gateway = isinstance(command, AuthorizeIn)
    channel = "GATEWAY" if gateway else "MANUAL"
    gate = await locked_gate(db, scope)
    t = await get_ticket(db, ticket_id, scope, lock=True)
    digest = sha256(
        rfc8785.dumps([actor, scope, ticket_id, channel, command.model_dump()])
    ).hexdigest()
    seen = await db.scalar(
        select(TicketClaim).where(TicketClaim.scope == scope, TicketClaim.command_key == key)
    )
    if seen:
        if seen.request_digest != digest:
            deny("IDEMPOTENCY_CONFLICT")
        return TicketOut.model_validate_json(seen.result_json)
    if gate != "OPEN":
        deny("TRADING_GATE_CLOSED", 403)
    existing_claim = await db.get(TicketClaim, t.id)
    if t.channel or t.status != "OPEN" or existing_claim is not None:
        deny("TICKET_ALREADY_CLOSED")
    if t.revision != command.expected_revision:
        deny("REVISION_CONFLICT")
    legs = await get_ticket_legs(db, t.id, scope, lock=True)
    manifest = await checked_manifest(db, t, legs)
    if isinstance(command, AuthorizeIn):
        if command.grant_kind != "TEST_SIGNATURE" or command.manifest_digest != t.manifest_digest:
            deny("GRANT_MISMATCH", 403)
        await verify_signer(
            db, actor, scope, command.enrolled_key_id, command.signature_hex, manifest
        )
        t.authorized_at = datetime.now(UTC)
        leg = legs[0]
        db.add(
            OrderWalEvent(
                scope=scope,
                leg_id=leg.id,
                event_type="INTENT",
                price=t.bound_price,
                quantity=leg.quantity,
            )
        )
        db.add(
            OrderProjection(
                id=str(uuid4()), leg_id=leg.id, status="INTENT", updated_at=t.authorized_at
            )
        )
    t.channel, t.status = channel, "AUTHORIZED" if gateway else "MANUAL_CLAIMED"
    result = view(t, legs)
    db.add(
        TicketClaim(
            ticket_id=t.id,
            scope=scope,
            actor=actor,
            command_key=key,
            request_digest=digest,
            channel=channel,
            manifest=manifest.decode(),
            enrolled_key_id=command.enrolled_key_id if isinstance(command, AuthorizeIn) else None,
            signature_hex=command.signature_hex if isinstance(command, AuthorizeIn) else None,
            result_json=result.model_dump_json(),
        )
    )
    await db.flush()
    await append_audit_event(
        db,
        scope=scope,
        actor=actor,
        event_type=f"TICKET_CLAIMED_{channel}",
        causal_refs=[ticket_id],
        payload_redacted={"digest": t.manifest_digest},
    )
    return result


async def transition(
    db: AsyncSession,
    ticket_id: str,
    scope: str,
    actor: str,
    revision: int,
    event: str,
    details: dict[str, Any],
) -> TicketOut:
    t = await get_ticket(db, ticket_id, scope, lock=True)
    if t.revision != revision:
        deny("REVISION_CONFLICT")
    if event == "DECLINED":
        if t.channel or t.status != "OPEN":
            deny("TICKET_ALREADY_CLOSED")
        t.status = event
    else:
        owner = await db.get(TicketClaim, t.id)
        if (
            not owner
            or owner.scope != scope
            or owner.actor != actor
            or owner.channel != "MANUAL"
            or t.channel != "MANUAL"
            or t.status != "MANUAL_CLAIMED"
        ):
            deny("MANUAL_CLAIM_REQUIRED")
        if event == "PENDING_CLEARANCE":
            t.status = event
        elif event != "MANUAL_OBSERVATION":
            deny("INVALID_EVENT")
    await db.flush()
    await append_audit_event(
        db,
        scope=scope,
        actor=actor,
        event_type=event,
        causal_refs=[ticket_id],
        payload_redacted=details,
    )
    return view(t, await get_ticket_legs(db, t.id, scope))
