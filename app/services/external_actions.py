"""AR-002/004 operator units of work. No strategy grant can authorize these actions."""

from datetime import UTC, datetime
from uuid import uuid4

import rfc8785
from fastapi import HTTPException
from sqlalchemy import select

from app.brokers import alpaca_paper as paper
from app.brokers import external_actions as broker
from app.config import settings
from app.database import async_session_factory
from app.models.account import Account
from app.models.external_actions import ExternalAction, ExternalAttempt, ExternalEvent, ExternalSlot
from app.models.gate import TradingGate
from app.models.momentum_worker import MomentumRunPosition
from app.models.ticket import Ticket, TicketLeg
from app.research.decisions import digest
from app.services.ticket_service import verify_signer


def now():
    return datetime.now(UTC)


def environment(t):
    if (
        settings.TRADING_MODE != "PAPER"
        or settings.ENVIRONMENT not in {"test", "paper"}
        or not settings.INSTALLATION_ID
        or t["scope"] != settings.gate_scope
    ):
        raise ValueError("EXTERNAL_SCOPE_CHANGED")


async def bound(db, t, *, for_write):
    environment(t)
    if for_write:
        gate = await db.scalar(
            select(TradingGate)
            .where(
                TradingGate.environment == settings.ENVIRONMENT,
                TradingGate.installation_id == settings.INSTALLATION_ID,
            )
            .with_for_update()
        )
        if not gate or gate.gate_status != "FROZEN":
            raise ValueError("FROZEN_STRATEGY_REQUIRED")
    account = await db.get(Account, t["desk"], with_for_update=for_write)
    if not account or account.scope != t["scope"] or account.broker_account_ref != t["native"]:
        raise ValueError("EXTERNAL_ACCOUNT_CHANGED")
    paper.assert_binding(account)
    if for_write:
        if not settings.OWNER_SUBJECT or t["owner"] != settings.OWNER_SUBJECT:
            raise ValueError("EXACT_OWNER_REQUIRED")
        # An active strategy plan or historical desk ticket on this asset makes
        # a balance-only claim of external ownership insufficient in V1.
        if await db.scalar(
            select(Ticket.id)
            .join(TicketLeg)
            .where(
                Ticket.scope == t["scope"],
                TicketLeg.account_id == t["desk"],
                Ticket.instrument_id == t["asset"],
            )
            .limit(1)
        ) or await db.scalar(
            select(MomentumRunPosition.id)
            .where(
                MomentumRunPosition.scope == t["scope"],
                MomentumRunPosition.account_id == t["desk"],
                MomentumRunPosition.terms["plan"]["asset"].as_string() == t["asset"],
                MomentumRunPosition.state.not_in(["CLOSED", "ENTRY_SKIPPED"]),
            )
            .limit(1)
        ):
            raise ValueError("EXTERNAL_OWNERSHIP_UNCONFIRMED")


async def prepare(
    *,
    desk,
    key_id,
    asset,
    symbol,
    kind,
    units,
    stop,
    limit,
    expires_at,
    sessions=async_session_factory,
    sample=broker.sample,
    clock=now,
):
    async with sessions() as db:
        a = await db.get(Account, desk)
        if not a:
            raise ValueError("UNKNOWN_DESK")
        t = dict(
            profile=broker.PROFILE,
            mode="PAPER",
            scope=settings.gate_scope,
            desk=desk,
            native=a.broker_account_ref,
            asset=asset,
            symbol=symbol,
            owner=settings.OWNER_SUBJECT,
            keyId=key_id,
            kind=kind,
            units=units,
            stop=stop,
            limit=limit,
            nonce=str(uuid4()),
            validFrom=clock().isoformat(),
            expiresAt=expires_at,
        )
        await bound(db, t, for_write=True)
    b = await sample(t)
    t.update(holding=b["held"], inventoryDigest=broker.inventory_digest(b["fills"]))
    broker.preflight(t, b, clock())
    return t


async def proof(db, t, signature):
    await verify_signer(db, t["owner"], t["scope"], t["keyId"], signature, rfc8785.dumps(t))


async def latest(db, ref):
    return await db.scalar(
        select(ExternalEvent)
        .where(ExternalEvent.action == ref)
        .order_by(ExternalEvent.seq.desc())
        .limit(1)
    )


def event(db, ref, body):
    db.add(ExternalEvent(action=ref, at=now(), body=body))
    return body


async def authorize(
    t, signature, *, sessions=async_session_factory, sample=broker.sample, clock=now
):
    broker.wire(t)
    ref = digest(t)
    async with sessions.begin() as db:
        await bound(db, t, for_write=True)
        await proof(db, t, signature)
        if await db.get(ExternalAction, ref):
            return ref
    b = await sample(t)
    async with sessions.begin() as db:
        await bound(db, t, for_write=True)
        await proof(db, t, signature)
        if await db.get(ExternalAction, ref):
            return ref
        broker.preflight(t, b, clock())
        if await db.get(ExternalSlot, (t["native"], t["asset"])):
            raise ValueError("EXTERNAL_ACTION_ALREADY_RESERVED")
        db.add(
            ExternalAction(
                id=ref,
                nonce=t["nonce"],
                scope=t["scope"],
                desk=t["desk"],
                terms=t,
                signature=signature,
            )
        )
        await db.flush()
        db.add(ExternalSlot(native=t["native"], asset=t["asset"], action=ref))
        event(db, ref, {"state": "AUTHORIZED"})
    return ref


async def action(db, ref):
    a = await db.get(ExternalAction, ref)
    if not a or digest(a.terms) != ref:
        raise ValueError("UNKNOWN_EXTERNAL_ACTION")
    environment(a.terms)
    return a


async def check_slot(db, t, ref):
    slot = await db.get(ExternalSlot, (t["native"], t["asset"]), with_for_update=True)
    if not slot or slot.action != ref:
        raise ValueError("EXTERNAL_RESERVATION_MISMATCH")
    return slot


async def dispatch(
    ref, *, sessions=async_session_factory, sample=broker.sample, send=broker.send, clock=now
):
    async with sessions() as db:
        a = await action(db, ref)
        t, signature = a.terms, a.signature
        if await db.get(ExternalAttempt, ref):
            return (await latest(db, ref)).body
    broker.released(t, clock())
    b = await sample(t)

    async def verify(db, b):
        await check_slot(db, t, ref)
        await proof(db, t, signature)
        broker.released(t, clock())
        broker.preflight(t, b, clock())

    async with sessions.begin() as db:
        await bound(db, t, for_write=True)
        if await db.get(ExternalAttempt, ref):
            return (await latest(db, ref)).body
        await verify(db, b)
        db.add(ExternalAttempt(action=ref))
        event(db, ref, {"state": "UNKNOWN", "reason": "COMMITTED_SEND_ATTEMPT"})

    async def prewrite():
        fresh = await sample(t)
        async with sessions.begin() as db:
            await bound(db, t, for_write=True)
            await verify(db, fresh)
            if not await db.get(ExternalAttempt, ref):
                raise ValueError("EXTERNAL_ATTEMPT_REQUIRED")

    try:
        native_id = await send(t, prewrite)
        if not native_id:
            raise ValueError("EXTERNAL_ACK_MISSING")
    except Exception:
        # No error response or timeout can clear an attempt. Never re-dispatch.
        state = {"state": "UNKNOWN", "reason": "DISPATCH_UNCONFIRMED"}
    else:
        state = {"state": "ACKNOWLEDGED", "protected": 0, "ackId": native_id}
    async with sessions.begin() as db:
        await db.get(ExternalAction, ref, with_for_update=True)
        current = await latest(db, ref)
        if current.body.get("reason") != "COMMITTED_SEND_ATTEMPT":
            return current.body
        return event(db, ref, state)


async def reconcile(ref, *, sessions=async_session_factory, sample=broker.sample):
    async with sessions() as db:
        a = await action(db, ref)
        t = a.terms
        await bound(db, t, for_write=False)
        prev = await latest(db, ref)
        seq = prev.seq
        if not await db.get(ExternalAttempt, ref) or prev.body["state"] == "TERMINAL":
            return prev.body
        confirmed = await db.scalar(
            select(ExternalEvent.body)
            .where(ExternalEvent.action == ref, ExternalEvent.body["ids"].as_string().is_not(None))
            .order_by(ExternalEvent.seq.desc())
            .limit(1)
        )
        ack = await db.scalar(
            select(ExternalEvent.body["ackId"].as_string())
            .where(
                ExternalEvent.action == ref, ExternalEvent.body["ackId"].as_string().is_not(None)
            )
            .limit(1)
        )
    b = None
    try:
        b = await sample(t, lookup=True)
        state = broker.reconcile(t, b)
        if ack and ack != state["ids"][0]:
            raise ValueError("EXTERNAL_ACK_LOOKUP_CONFLICT")
        if confirmed and (
            confirmed["ids"] != state["ids"]
            or not confirmed["executionEvidence"].items() <= state["executionEvidence"].items()
            or confirmed["sold"] > state["sold"]
        ):
            raise ValueError("EXTERNAL_CORRECTION_REQUIRES_REVIEW")
    except (ValueError, HTTPException, ArithmeticError, KeyError, TypeError, OSError) as exc:
        state = dict(
            state="UNKNOWN",
            protected=0,
            riskUsd=str(b["held"] * b["mark"]) if b is not None else None,
            observedAt=b["end"].isoformat() if b is not None else None,
            reason=str(exc) if type(exc) is ValueError else "EXTERNAL_OBSERVATION_UNAVAILABLE",
        )
    async with sessions.begin() as db:
        await db.get(ExternalAction, ref, with_for_update=True)
        current = await latest(db, ref)
        if current.seq != seq:
            return current.body
        slot = await check_slot(db, t, ref)
        if state["state"] == "TERMINAL":
            await db.delete(slot)
        return event(db, ref, state)


async def expire(ref, *, sessions=async_session_factory, clock=now):
    """Release only an expired, provably never-attempted authorization."""
    async with sessions.begin() as db:
        a = await action(db, ref)
        t = a.terms
        await bound(db, t, for_write=False)
        slot = await check_slot(db, t, ref)
        if clock() < paper.stamp(t["expiresAt"]) or await db.get(ExternalAttempt, ref):
            raise ValueError("EXTERNAL_CLAIM_NOT_EXPIRABLE")
        await db.delete(slot)
        return event(db, ref, {"state": "EXPIRED_UNSENT"})


async def status(ref, *, sessions=async_session_factory):
    async with sessions() as db:
        a = await action(db, ref)
        events = (
            await db.scalars(
                select(ExternalEvent).where(ExternalEvent.action == ref).order_by(ExternalEvent.seq)
            )
        ).all()
        return dict(
            action=ref,
            wire=broker.wire(a.terms),
            history=[dict(at=e.at.isoformat(), **e.body) for e in events],
        )
