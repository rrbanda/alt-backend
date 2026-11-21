"""Owner-enabled, nonrenewable, generation-zero mechanical procedure."""

import json
from datetime import datetime

from sqlalchemy import select, text

from app.brokers import alpaca_paper as p
from app.config import settings as s
from app.models.account import Account
from app.models.gate import TradingGate
from app.research.decisions import digest
from app.services.audit import append_audit_event
from app.services.validation_gate import ACK, LIMITS, PROFILE, owner
from app.services.validation_timed_exit import POLICY

MODE = "PAPER_AUTO_AAPL_20261123_ONCE"
ENTRY_END = "2026-11-23T09:46:00-05:00"
FREEZE_AT = "2026-11-21T03:03:05.821536Z"


def policy(desk, native, asset):
    return dict(
        mode=MODE,
        environment="PAPER",
        scope=s.gate_scope,
        desk=desk,
        account=native,
        gateId=1,
        generation=0,
        historicalCause="UNKNOWN",
        owner=s.OWNER_SUBJECT,
        limits=LIMITS,
        exception=ACK,
        expires=ENTRY_END,
        enabledStrategies=[],
        order=dict(
            kind="MECHANICAL",
            asset=asset,
            symbol="AAPL",
            qty=1,
            side="buy",
            limit="342.56",
            stop="339.13",
            target="349.42",
            feeBound="0.10",
            orderClass="bracket",
            tif="gtc",
            extendedHours=False,
            validFrom="2026-11-23T09:45:00-05:00",
            cancelAt="2026-11-23T10:00:00-05:00",
            exitPolicy=POLICY,
            timeExit=dict(
                side="sell",
                qty=1,
                orderType="limit",
                timeInForce="ioc",
                minPrice="339.13",
                residual="ONE_ORIGINAL_PRICE_OCO",
                extendedHours=False,
                protectDuringPause=True,
                recoveryUntil="2026-11-23T16:00:00-05:00",
                **{"from": "2026-11-23T15:45:00-05:00", "until": "2026-11-23T15:55:00-05:00"},
            ),
        ),
    )


def intent(body):
    return dict(
        activation=digest(body),
        generation=0,
        profile=PROFILE,
        authorizationMode=MODE,
        desk=body["desk"],
        native=body["account"],
        order=body["order"],
        scope=body["scope"],
        expires=body["expires"],
    )


def configured(native):
    if (
        not s.MOMENTUM_PAPER_AUTO
        or s.TRADING_MODE != "PAPER"
        or s.ENVIRONMENT != "paper"
        or s.INSTALLATION_ID != "local-strategy-shadow"
        or not native
        or native != s.MOMENTUM_VALIDATION_ACCOUNT_ID
        or s.ALPACA_BASE_URL.rstrip("/") not in {p.PAPER, p.PAPER + "/v2"}
        or s.POSTFILL_PAPER_ENABLED
        or s.PAPER_AUTO_APPROVE
        or not s.OWNER_SUBJECT
    ):
        raise ValueError("PAPER_AUTO_DISABLED")


async def pinned(db, desk, native, *, lock):
    configured(native)
    stmt = select(TradingGate).where(TradingGate.id == 1)
    gate = await db.scalar(stmt.with_for_update() if lock else stmt)
    epoch = await db.scalar(
        text("select generation from paper_validation_epochs where scope=:s"), dict(s=s.gate_scope)
    )
    a = await db.get(Account, desk, with_for_update=lock)
    if (
        not gate
        or gate.environment != "paper"
        or gate.installation_id != s.INSTALLATION_ID
        or gate.gate_status != "FROZEN"
        or gate.updated_at != p.stamp(FREEZE_AT)
        or epoch != 0
        or not a
        or a.scope != s.gate_scope
        or a.broker_account_ref != native
    ):
        raise ValueError("PAPER_AUTO_ORIGINAL_GENERATION_REQUIRED")
    p.assert_binding(a)


async def enable(db, user, desk, native, approved_digest, *, sample=None, read=p.read, clock=None):
    from datetime import UTC, timedelta

    from app.services.validation_book import account_sample, no_competing_reservations

    owner(user)
    configured(native)
    obs = await (sample or account_sample)(native)
    a = await read("/assets/AAPL")
    if (
        a["symbol"] != "AAPL"
        or a["class"] != "us_equity"
        or not a["tradable"]
        or a["status"] != "active"
    ):
        raise ValueError("AAPL_IDENTITY_UNKNOWN")
    body = policy(desk, native, a["id"])
    ref = digest(body)
    t = intent(body)
    i = digest(t)
    expires = p.stamp(ENTRY_END)
    await pinned(db, desk, native, lock=True)
    now = clock() if clock else datetime.now(UTC)
    if (
        approved_digest != ref
        or now >= expires
        or obs["native"] != native
        or not obs["reconciled"]
        or not now - timedelta(seconds=5) <= obs["at"] <= now
        or a["id"] in obs["externalAssets"]
        or obs["openOrderIds"]
    ):
        raise ValueError("PAPER_AUTO_ENABLEMENT_INVALID")
    from decimal import Decimal

    if Decimal(obs["availableCash"]) < 25000:
        raise ValueError("SLEEVE_CAPACITY_UNKNOWN")
    await no_competing_reservations(db, desk, native)
    base = dict(
        at=obs["at"].isoformat(),
        externalAssets=obs["externalAssets"],
        allocation="25000",
        accountEquity=obs["accountEquity"],
        availableCash=obs["availableCash"],
        mode=MODE,
    )
    kw = dict(
        s=s.gate_scope,
        d=desk,
        n=native,
        ref=ref,
        i=i,
        end=expires,
        b=json.dumps(base),
        t=json.dumps(t),
        p=json.dumps(body),
        owner=user.id,
    )
    await db.execute(
        text("""insert into paper_validation_gates
      (scope,desk,native,generation,expires,activation,baseline,state)
      values(:s,:d,:n,0,:end,:ref,cast(:b as jsonb),'PAPER_TEST_READY')"""),
        kw,
    )
    await db.execute(
        text("""insert into paper_validation_tickets
      (id,scope,desk,activation,generation,terms,expires)
      values(:i,:s,:d,:ref,0,cast(:t as jsonb),:end)"""),
        kw,
    )
    await db.execute(
        text("""insert into paper_auto_once
      (gate_id,generation,scope,desk,native,activation,ticket,owner_subject,policy)
      values(1,0,:s,:d,:n,:ref,:i,:owner,cast(:p as jsonb))"""),
        kw,
    )
    await append_audit_event(
        db,
        scope=s.gate_scope,
        actor=user.id,
        event_type="PAPER_AUTO_ONCE_ENABLED",
        causal_refs=[ref, i],
        payload_redacted=dict(gate=1, generation=0, cause="UNKNOWN"),
    )
    return i


async def check(db, desk, native, ident, *, lock):
    await pinned(db, desk, native, lock=lock)
    saved = (
        (
            await db.execute(
                text("""select policy,activation,ticket,owner_subject from paper_auto_once
       where scope=:s and desk=:d and native=:n and ticket=:i"""),
                dict(s=s.gate_scope, d=desk, n=native, i=ident),
            )
        )
        .mappings()
        .one_or_none()
    )
    if not saved:
        raise ValueError("PAPER_AUTO_NOT_AUTHORIZED")
    body = policy(desk, native, saved["policy"]["order"]["asset"])
    if (
        body != saved["policy"]
        or digest(body) != saved["activation"]
        or digest(intent(body)) != ident
        or saved["owner_subject"] != s.OWNER_SUBJECT
    ):
        raise ValueError("PAPER_AUTO_POLICY_CHANGED")


async def cancel_under_fence(engine, t, send, oid):
    import asyncio
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    async with engine.connect() as cx:
        try:
            await cx.execute(
                text("select pg_advisory_lock(hashtextextended('pv-submit:'||:s,0))"),
                dict(s=s.gate_scope),
            )
            await cx.commit()
            async with AsyncSession(bind=cx) as db:
                await check(db, t["desk"], t["native"], t["id"], lock=False)
                await db.commit()
            async with asyncio.timeout(3):
                await send("DELETE", "/" + str(UUID(oid)))
        finally:
            await cx.invalidate()
