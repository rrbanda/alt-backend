"""Scoped ticket review/claims. Only the isolated offline test profile is eligible."""

import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, NoReturn

import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import HTTPException
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.account import Account
from app.models.gate import TradingGate
from app.models.risk import Reservation
from app.models.ticket import EnrolledSigner, Ticket, TicketClaim, TicketLeg
from app.schemas.tickets import TicketLegOut, TicketOut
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
            "profile": t.protection_policy or "offline-limit-stop-v1",
            **({"dayCandidate": t.day_candidate} if t.day_candidate else {}),
            **(
                {"paperFunding": json.loads(t.broker_balance_terms)}
                if t.broker_balance_terms
                else {}
            ),
            **({"unrelatedInventoryDigest": t.inventory_digest} if t.inventory_digest else {}),
            **({"quotePolicy": t.quote_policy} if t.quote_policy is not None else {}),
            **(
                {"qualificationDigest": t.qualification_digest}
                if t.qualification_digest is not None
                else {}
            ),
            **(
                {
                    "purpose": "ONE_USE_PROTECTED_PAPER_CONFORMANCE",
                    "maxFeeUsd": _decimal(t.conformance_fee_usd),
                    "protection": "GTC_SELL_STOP_PER_CONFIRMED_FILL",
                    "coverageGap": "UNPROTECTED_UNTIL_WORKING",
                    "timedExitAuthorized": False,
                }
                if t.conformance_fee_usd is not None
                else {}
            ),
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


async def locked_gate(db: AsyncSession, scope: str, *, momentum_self=None) -> str | None:
    if not settings.INSTALLATION_ID or scope != settings.gate_scope:
        deny("INVALID_SCOPE", 403)
    state = await db.scalar(
        select(TradingGate.gate_status)
        .where(
            TradingGate.installation_id == settings.INSTALLATION_ID,
            TradingGate.environment == settings.ENVIRONMENT,
        )
        .with_for_update()
    )
    if state == "OPEN":
        from app.models.momentum_worker import MomentumRunPosition

        q = (
            select(MomentumRunPosition.id)
            .where(
                MomentumRunPosition.scope == scope,
                MomentumRunPosition.state.in_(
                    ["DISPATCH_UNKNOWN", "RECONCILE", "RESIZE_PENDING", "EXIT_PENDING"]
                ),
            )
            .limit(1)
        )
        if momentum_self:
            q = q.where(MomentumRunPosition.id != momentum_self)
        if await db.scalar(q):
            return "FROZEN"
        from app.models.momentum import MomentumOcoAttempt

        if await db.scalar(
            select(MomentumOcoAttempt.id)
            .where(
                MomentumOcoAttempt.scope == scope,
                MomentumOcoAttempt.state.in_(["UNKNOWN", "RECONCILE"]),
            )
            .limit(1)
        ):
            return "FROZEN"
    return state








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
        if t.qualification_digest:
            from app.models.opening import OpeningJob

            prepared = await db.scalar(
                select(OpeningJob.id).where(
                    OpeningJob.ticket_id == t.id,
                    OpeningJob.state == "TICKET_REVIEWABLE",
                    OpeningJob.scope == scope,
                )
            )
            if prepared:
                for reserve in (
                    await db.scalars(
                        select(Reservation)
                        .where(
                            Reservation.scope == scope,
                            Reservation.ticket_id == t.id,
                            Reservation.status == "ACTIVE",
                        )
                        .with_for_update()
                    )
                ).all():
                    reserve.status = "CANCELLED"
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
