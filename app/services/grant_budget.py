"""Budget overlay for an already-qualified funded decision. No strategy or broker grants here."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from hashlib import sha256

from fastapi import HTTPException
from sqlalchemy import func, select

from app.models.risk import GrantCharge
from app.models.strategy import StrategyActivation
from app.research.decisions import digest
from app.services.activations import PaperLimits, grant_state, manifest


@dataclass(frozen=True)
class GrantReference:
    activation_id: str
    activation_revision: int
    source_event_key: str
    scheduled_run: str | None = None
    desk_signal: str | None = None


def deny(code):
    raise HTTPException(409, {"error": code})


async def headroom(db, user, account_id, version, ref, risk, active, now: datetime, bound, fee):
    """Caller holds gate and account locks; acquire grant lock before reading usage."""
    a = await db.scalar(
        select(StrategyActivation)
        .where(
            StrategyActivation.id == ref.activation_id,
            StrategyActivation.account_id == account_id,
            StrategyActivation.scope == user.scope,
            StrategyActivation.actor == user.id,
            StrategyActivation.mode == "PAPER",
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not a or not a.active or a.version != version or a.revision != ref.activation_revision:
        deny("ACTIVATION_CHANGED")
    if grant_state(a, now) != "QUALIFICATION_REQUIRED":
        deny("SIGNED_GRANT_REQUIRED")
    fingerprint = sha256(manifest(a).encode()).hexdigest()
    if fingerprint != a.signed_grant["digest"]:
        deny("GRANT_DIGEST_MISMATCH")
    if not ref.source_event_key:
        deny("MARKET_EVENT_REQUIRED")
    key = digest([a.scope, a.actor, a.mode, account_id, a.version, ref.source_event_key])
    if await db.scalar(select(GrantCharge.ticket_id).where(GrantCharge.event_key == key)):
        deny("EVENT_ALREADY_CHARGED")
    limits = PaperLimits.model_validate(a.requested_limits)
    count, total = (
        await db.execute(
            select(func.count(), func.coalesce(func.sum(GrantCharge.charged_usd), 0))
            .select_from(GrantCharge)
            .where(GrantCharge.activation_id == a.id, GrantCharge.grant_digest == fingerprint)
        )
    ).one()
    if count >= limits.maxOrders:
        deny("GRANT_ORDER_COUNT_EXHAUSTED")
    if (
        risk.gross_exposure_usd is None
        or not risk.gross_exposure_usd.is_finite()
        or risk.gross_exposure_usd < 0
    ):
        deny("ACCOUNT_GROSS_EXPOSURE_REQUIRED")
    # Gross exposure evidence includes positions and external commitments. Internal
    # active commitments are consumed separately under the account lock.
    pending = sum(r.reserved_usd for r, _ in active if r.account_id == account_id)
    available = min(
        Decimal(limits.maxOrderUsd) - fee,
        Decimal(limits.maxTotalUsd) - total - fee,
        Decimal(limits.maxExposureUsd) - risk.gross_exposure_usd - pending,
    )
    units = int(max(Decimal(0), available) / bound)
    if units < 1:
        deny("GRANT_DOLLAR_LIMIT_REACHED")
    return units, dict(event_key=key, activation_id=a.id, grant_digest=fingerprint)


async def verify_charge(db, ticket, leg):
    charge = await db.get(GrantCharge, ticket.id)
    if charge is None:
        return
    from datetime import UTC

    a = await db.scalar(
        select(StrategyActivation)
        .where(
            StrategyActivation.id == charge.activation_id,
            StrategyActivation.account_id == leg.account_id,
            StrategyActivation.scope == ticket.scope,
            StrategyActivation.version == ticket.strategy_version,
            StrategyActivation.mode == "PAPER",
        )
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if (
        not a
        or grant_state(a, datetime.now(UTC)) != "QUALIFICATION_REQUIRED"
        or (sha256(manifest(a).encode()).hexdigest() != charge.grant_digest)
    ):
        deny("TICKET_GRANT_NO_LONGER_VALID")
    return a


async def timed_scope_blocker(db, ticket, leg, entry_terms):
    """Check only owner authority. The gateway checks independent broker qualification."""
    try:
        activation = await verify_charge(db, ticket, leg)
    except HTTPException as exc:
        if exc.detail != {"error": "TICKET_GRANT_NO_LONGER_VALID"}:
            raise
        return "EXIT_CURRENT_GRANT_REQUIRED"
    if (
        activation is None
        or activation.actor != entry_terms["owner"]
        or activation.signed_grant["digest"] != entry_terms["grantDigest"]
    ):
        return "EXIT_CURRENT_GRANT_REQUIRED"
    if (activation.requested_limits or {}).get("timedExitPolicy") == "CURRENT_GRANT_SESSION20_V1":
        return None
    return "EXIT_TIMED_SCOPE_REQUIRED"
