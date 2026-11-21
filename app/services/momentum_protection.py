"""Commit once before OCO I/O. An ambiguous submission only permits lookup on restart."""

from types import SimpleNamespace
import httpx
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from app.brokers import momentum_oco
from app.config import settings
from app.database import async_session_factory
from app.models.momentum import MomentumOcoAttempt as Attempt
from app.services.postfill_engine import incident
from app.services.ticket_service import locked_gate


async def protect(
    *,
    scope,
    desk,
    parent,
    execution,
    asset,
    symbol,
    units,
    stop,
    target,
    tick,
    account,
    capability,
    verify,
    transport,
    sessions=async_session_factory,
):
    """Private adapter interface. verify is the gateway's current authority and
    ownership check: return independently verified shares free for THIS group,
    accounting for competing orders, other groups and all intervening fills.
    transport must lookup nested orders by client ID; an ACK is never protection.
    """
    if (
        settings.gate_scope != scope
        or settings.TRADING_MODE != "PAPER"
        or settings.ENVIRONMENT not in {"test", "paper"}
    ):
        raise ValueError("PAPER_SCOPE_REQUIRED")
    context = SimpleNamespace(scope=scope, leg_id=parent, terms=dict(deskAccount=desk))
    if capability not in {"PER_FILL", "AGGREGATE"}:
        async with sessions.begin() as db:
            await incident(db, context, "MOM_OCO_CAPABILITY_UNKNOWN")
        return "RECONCILE"
    group = execution if capability == "PER_FILL" else "aggregate"
    wire = momentum_oco.sell_pair(
        account=account,
        leg=parent,
        execution=group,
        asset=asset,
        symbol=symbol,
        units=units,
        stop=stop,
        target=target,
        tick=tick,
    )
    key = wire["client_order_id"]
    terms = dict(
        wire=wire,
        asset=asset,
        nativeAccount=account,
        capability=capability,
        execution=execution,
        parent=parent,
        scope=scope,
        deskAccount=desk,
    )
    async with sessions.begin() as db:
        if await locked_gate(db, scope) is None:
            await incident(db, context, "MOM_DEPLOYMENT_GATE_MISSING")
            return "RECONCILE"
        existing = (
            await db.scalars(
                select(Attempt)
                .where(
                    Attempt.scope == scope, Attempt.account_id == desk, Attempt.parent_id == parent
                )
                .with_for_update()
            )
        ).all()
        if any(r.terms["capability"] != capability for r in existing):
            await incident(db, context, "MOM_OCO_GROUP_MODE_CONFLICT")
            return "RECONCILE"
        inserted = await db.scalar(
            insert(Attempt)
            .values(
                id=key, scope=scope, account_id=desk, parent_id=parent, terms=terms, state="UNKNOWN"
            )
            .on_conflict_do_nothing(index_elements=["id"])
            .returning(Attempt.id)
        )
        claim = await db.get(Attempt, key)
        if (
            claim.scope != scope
            or claim.account_id != desk
            or claim.parent_id != parent
            or claim.terms != terms
        ):
            # Aggregate changes must not create a second pair while the first may execute.
            await incident(db, context, "MOM_OCO_BINDING_OR_RESIZE_UNCONFIRMED")
            return "RECONCILE"

    async def prewrite():
        async with sessions() as db:
            claim = await db.get(Attempt, key)
            if not claim or claim.terms != terms or claim.state != "UNKNOWN":
                raise ValueError("OCO_CLAIM_CHANGED")
        free = await verify(terms, for_write=True)
        if type(free) is not int or free != units:
            raise ValueError("OCO_QUANTITY_CHANGED")

    try:
        if inserted:
            await transport.send(wire, account, prewrite)
        # Always check independently, including after another worker's claim.
        nested = await transport.lookup(key, account)
        free = await verify(terms, for_write=False)
        observation = momentum_oco.working_pair(wire, asset, nested, units, free)
        async with sessions.begin() as db:
            claim = await db.get(Attempt, key, with_for_update=True)
            if claim.observation and claim.observation != observation:
                raise ValueError("NATIVE_ID_CHANGED")
            claim.state = "PROTECTED"
            claim.observation = observation
        return "PROTECTED"
    except (HTTPException, httpx.HTTPError, KeyError, ValueError, TypeError, ArithmeticError):
        async with sessions.begin() as db:
            claim = await db.get(Attempt, key, with_for_update=True)
            claim.state = "RECONCILE"
            await incident(db, context, "MOM_OCO_PROTECTION_UNKNOWN")
        return "RECONCILE"
