import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.auth import User
from app.config import settings
from app.research.decisions import digest
from app.services import validation_gate as v


@pytest.fixture
async def rig(engine, monkeypatch):
    native = str(uuid4())
    for k, val in dict(
        ENVIRONMENT="test",
        INSTALLATION_ID="validation-fixture",
        OWNER_SUBJECT="tester",
        MOMENTUM_VALIDATION_ACCOUNT_ID=native,
        TRADING_MODE="PAPER",
        BOT_MODE="PAPER",
        POSTFILL_PAPER_ENABLED=False,
        MOMENTUM_VALIDATION_WORKER=True,
    ).items():
        monkeypatch.setattr(settings, k, val)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    scope = settings.gate_scope
    async with factory.begin() as db:
        await db.execute(
            text("""insert into accounts
        (id,scope,type,name,sync_status,method,provider,broker_account_ref)
        values('desk',:scope,'TAXABLE','fixture','SYNCED','BROKER_READ','ALPACA',:native)"""),
            dict(scope=scope, native=native),
        )
        gid = await db.scalar(
            text("""insert into trading_gates(environment,installation_id,gate_status)
              values('test','validation-fixture','FROZEN') returning id""")
        )
    at = datetime.now(UTC)
    pin = v.LegacyHold(gid, 1, "a" * 64)
    user = User("tester", None, scope)
    obs = dict(
        native=native,
        at=at,
        reconciled=True,
        availableCash="30000",
        accountEquity="40000",
        externalAssets=["outside"],
        openOrderIds=[],
    )
    end = at + timedelta(minutes=5)
    ref = digest(v.terms("desk", native, end, pin))
    async with factory.begin() as db:
        with pytest.raises(ValueError, match="UNKNOWN_OR_SUPERSEDING"):
            await v.activate(db, user, "desk", native, end, ref, obs, at)
    monkeypatch.setitem(v.LEGACY_HOLDS, (scope, "desk", native), pin)
    async with factory.begin() as db:
        await v.activate(db, user, "desk", native, end, ref, obs, at)
        order = dict(
            kind="MECHANICAL",
            symbol="EX",
            asset="held-by-no-one",
            qty=2,
            limit="100",
            stop="95",
            target="110",
            side="buy",
            orderClass="bracket",
            extendedHours=False,
            tif="gtc",
            feeBound="1",
        )
        expires = at + timedelta(minutes=1)
        ident = digest(
            dict(
                activation=ref,
                generation=pin.generation,
                profile=v.PROFILE,
                desk="desk",
                native=native,
                order=order,
                scope=scope,
                expires=expires.isoformat(),
            )
        )
        await v.approve_ticket(db, user, "desk", native, order, ident, expires, at)
    book = dict(
        native=native,
        isOpen=True,
        reconciled=True,
        protected=True,
        streamHealthy=True,
        lossPaused=False,
        at=at,
        quoteAt=at,
        occupiedAssets=["outside"],
        slots=0,
        bid="99.98",
        ask="100",
        freeAccountCash="30000",
        freeSleeveCash="25000",
        sleeveEquity="25000",
        openAndReservedRisk="0",
        sectorUsed="0",
    )
    return factory, native, at, ident, book


async def test_emergency_refreeze_keeps_only_lookup_after_restart(rig):
    factory, n, at, i, b = rig
    async with factory.begin() as db:
        client = await v.claim(db, "desk", n, i, at, b)
    async with factory.begin() as db:
        with pytest.raises(ValueError):
            await v.claim(db, "desk", n, i, at, b)
        await db.execute(
            text(
                "update trading_gates set gate_status='FROZEN' "
                "where installation_id='validation-fixture'"
            )
        )
    async with factory.begin() as db:
        assert (
            await db.scalar(text("select state from paper_validation_gates"))
        ) == "PAPER_TEST_PAUSED"
        with pytest.raises(ValueError, match="SUPERSEDING_FREEZE"):
            await v.claim(db, "desk", n, i, at, b)
        assert await v.managing(db, "desk", n) == [client]
        assert await db.scalar(text("select gate_status from trading_gates")) == "FROZEN"


async def test_invalid_ticket_or_worker(rig, monkeypatch):
    factory, n, at, i, b = rig
    async with factory.begin() as db:
        with pytest.raises(ValueError):
            await v.claim(db, "desk", str(uuid4()), i, at, b)
        with pytest.raises(ValueError):
            await v.claim(db, "desk", n, i, at + timedelta(minutes=2), b)
        for change in [
            dict(quoteAt=at - timedelta(minutes=1)),
            dict(freeAccountCash="1"),
            dict(occupiedAssets=["held-by-no-one"]),
            dict(openAndReservedRisk="495"),
            dict(slots=5),
            dict(protected=False),
            dict(lossPaused=True),
        ]:
            with pytest.raises(ValueError):
                await v.claim(db, "desk", n, i, at, b | change)
        with monkeypatch.context() as patch:
            patch.setattr(settings, "TRADING_MODE", "LIVE")
            with pytest.raises(ValueError):
                await v.claim(db, "desk", n, i, at, b)
        with monkeypatch.context() as patch:
            patch.setattr(settings, "MOMENTUM_VALIDATION_WORKER", False)
            with pytest.raises(ValueError):
                await v.claim(db, "desk", n, i, at, b)
        await db.execute(text("update paper_validation_tickets set revoked=true"))
        with pytest.raises(ValueError):
            await v.claim(db, "desk", n, i, at, b)
        assert await v.managing(db, "desk", n) == []


async def refreeze(factory):
    async with factory.begin() as db:
        await db.execute(text("update trading_gates set gate_status='FROZEN'"))


async def test_stop_between_commit_and_final_handoff(rig, engine):
    f, n, at, i, b = rig
    reads = 0

    async def sample():
        nonlocal reads
        reads += 1
        if reads == 2:
            await refreeze(f)
        return b

    async def forbidden(*_):
        pytest.fail("stale ticket reached transport")

    with pytest.raises(ValueError, match="SUPERSEDING_FREEZE"):
        await v.dispatch_once(
            f, engine, "desk", n, i, sample=sample, send=forbidden, clock=lambda: at
        )
    async with f.begin() as db:
        assert await db.scalar(text("select generation from paper_validation_epochs")) == 2
        assert await db.scalar(text("select generation from paper_validation_tickets")) == 1
        assert (
            await db.scalar(text("select client_id from paper_validation_stop_recovery"))
            == "pv-" + i[:40]
        )


async def test_stop_serializes_with_handoff_and_restart_after_unknown_ack(rig, engine):
    f, n, at, i, b = rig
    inside, finish = asyncio.Event(), asyncio.Event()
    sent = []

    async def sample():
        return b

    async def transport(cid, terms):
        assert terms["generation"] == 1
        sent.append(cid)
        inside.set()
        await finish.wait()
        raise TimeoutError("fixture lost ACK")

    async def dispatch():
        return await v.dispatch_once(
            f, engine, "desk", n, i, sample=sample, send=transport, clock=lambda: at
        )

    writer = asyncio.create_task(dispatch())
    await asyncio.wait_for(inside.wait(), 3)
    async with f.begin() as db:
        assert not await db.scalar(
            text("select pg_try_advisory_xact_lock(hashtextextended(:s,0))"),
            dict(s="pv-submit:" + settings.gate_scope),
        )
    # Exercise the stop statement itself, rather than assuming it takes the
    # same lock as the final check. This stop cannot commit during handoff.
    with pytest.raises(DBAPIError) as blocked:
        async with f.begin() as db:
            await db.execute(text("set local lock_timeout='100ms'"))
            await db.execute(text("update trading_gates set gate_status='FROZEN'"))
    assert blocked.value.orig.sqlstate == "55P03"
    stopping = asyncio.create_task(refreeze(f))
    # Confirm a real second connection is blocked in the stop UPDATE when the
    # fixture loses its ACK (not merely that a coroutine was scheduled).
    async with asyncio.timeout(2):
        async with engine.connect() as observer:
            while not await observer.scalar(
                text("""select exists(select 1 from pg_stat_activity
                where datname=current_database() and pid<>pg_backend_pid()
                and query like 'update trading_gates%' and cardinality(pg_blocking_pids(pid))>0)""")
            ):
                await asyncio.sleep(0.01)
    finish.set()
    with pytest.raises(TimeoutError, match="lost ACK"):
        await writer
    await stopping
    with pytest.raises(ValueError):
        await dispatch()
    async with f.begin() as db:
        assert sent == await v.managing(db, "desk", n) == ["pv-" + i[:40]]
        assert await db.scalar(text("select count(*) from paper_validation_stop_recovery")) == 1
        assert (
            await db.scalar(text("select handoff_status from paper_validation_handoff_status"))
            == "UNKNOWN_IN_FLIGHT"
        )
