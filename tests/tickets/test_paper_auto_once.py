import asyncio
from datetime import datetime
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.auth import User
from app.config import settings
from app.research.decisions import digest
from app.services import paper_auto as auto
from app.services import validation_gate as gate
from app.validation_worker import wire


@pytest.fixture
async def original(engine, monkeypatch):
    n = str(uuid4())
    asset = str(uuid4())
    desk = "testdesk"
    for k, v in dict(
        ENVIRONMENT="paper",
        INSTALLATION_ID="local-strategy-shadow",
        OWNER_SUBJECT="fixture-owner",
        MOMENTUM_VALIDATION_ACCOUNT_ID=n,
        MOMENTUM_PAPER_AUTO=True,
        TRADING_MODE="PAPER",
        MOMENTUM_VALIDATION_WORKER=True,
        BOT_MODE="PAPER",
        POSTFILL_PAPER_ENABLED=False,
    ).items():
        monkeypatch.setattr(settings, k, v)
    f = async_sessionmaker(engine, expire_on_commit=False)

    def migrate(cx, op, rev):
        cfg = Config("alembic.ini")
        cfg.attributes["connection"] = cx
        op(cfg, rev)

    async with engine.begin() as cx:
        await cx.run_sync(migrate, command.downgrade, "0042")
        await cx.execute(
            text("""insert into trading_gates(id,environment,installation_id,gate_status,updated_at)
             values(1,'paper','local-strategy-shadow','FROZEN','2026-11-21 03:03:05.821536+00')""")
        )
        await cx.run_sync(migrate, command.upgrade, "0044")
        await cx.execute(
            text("""insert into accounts
             (id,scope,type,name,sync_status,method,provider,broker_account_ref)
             values(:d,:s,'TAXABLE','fixture','SYNCED','BROKER_READ','ALPACA',:n)"""),
            dict(d=desk, s=settings.gate_scope, n=n),
        )
    user = User(settings.OWNER_SUBJECT, None, settings.gate_scope)
    at = datetime.fromisoformat("2026-11-23T09:45:05-05:00")
    manifest = auto.policy(desk, n, asset)

    async def enable(who=user, ref=None):
        async def sample(bound):
            assert bound == n
            return dict(
                native=n,
                at=at,
                reconciled=True,
                externalAssets=["external-amzn"],
                openOrderIds=[],
                availableCash="40000",
                accountEquity="50000",
            )

        async def read(path):
            assert path == "/assets/AAPL"
            return dict(
                id=asset, symbol="AAPL", status="active", tradable=True, **{"class": "us_equity"}
            )

        async with f.begin() as db:
            return await auto.enable(
                db,
                who,
                desk,
                n,
                ref or digest(manifest),
                sample=sample,
                read=read,
                clock=lambda: at,
            )

    return f, enable, manifest, n, at


async def stop(f):
    async with f.begin() as db:
        await db.execute(text("update trading_gates set gate_status='FROZEN' where id=1"))


async def test_stop_before_first_enable_never_rearms(original):
    f, enable, m, n, at = original
    await stop(f)
    with pytest.raises(ValueError, match="ORIGINAL_GENERATION"):
        await enable()
    async with f.begin() as db:
        assert await db.scalar(text("select count(*) from paper_auto_once")) == 0
        assert await db.scalar(text("select generation from paper_validation_epochs")) == 1


@pytest.mark.parametrize("stop_before_send", [False, True])
async def test_single_enablement_one_handoff_no_restart_replay(
    original, engine, monkeypatch, stop_before_send
):
    f, enable, m, n, at = original
    with pytest.raises(ValueError):
        await enable(User("not-owner", None, settings.gate_scope))
    with pytest.raises(ValueError):
        await enable(ref=digest(m | {"enabledStrategies": ["unauthorized"]}))
    with monkeypatch.context() as mp:
        mp.setattr(settings, "TRADING_MODE", "LIVE")
        with pytest.raises(ValueError):
            await enable()
    outcomes = await asyncio.gather(enable(), enable(), return_exceptions=True)
    ok = [x for x in outcomes if isinstance(x, str)]
    assert len(ok) == 1 and sum(isinstance(x, IntegrityError) for x in outcomes) == 1
    i = ok[0]
    sent = []
    reads = 0

    async def sample():
        nonlocal reads
        reads += 1
        if reads == 2 and stop_before_send:
            await stop(f)
        return dict(
            native=n,
            isOpen=True,
            reconciled=True,
            protected=True,
            streamHealthy=True,
            lossPaused=False,
            at=at,
            quoteAt=at,
            occupiedAssets=["external-amzn"],
            slots=0,
            bid="342.50",
            ask="342.53",
            freeAccountCash="40000",
            freeSleeveCash="25000",
            sleeveEquity="25000",
            openAndReservedRisk="0",
            sectorUsed="0",
        )

    async def send(cid, terms):
        w = wire(cid, terms)
        assert w["symbol"] == "AAPL" and w["qty"] == "1" and w["order_class"] == "bracket"
        sent.append(w)
        raise TimeoutError("fixture lost acknowledgment")

    async def execute():
        return await gate.dispatch_once(
            f, engine, m["desk"], n, i, sample=sample, send=send, clock=lambda: at
        )

    with pytest.raises(ValueError if stop_before_send else TimeoutError):
        await execute()
    with pytest.raises(ValueError):
        await execute()
    assert len(sent) == int(not stop_before_send)
    if not stop_before_send:
        await stop(f)
    with pytest.raises(ValueError):
        await enable()
    async with f.begin() as db:
        assert await db.scalar(text("select count(*) from paper_auto_once")) == 1
        assert await db.scalar(text("select count(*) from paper_validation_tickets")) == 1
        assert (
            await db.scalar(text("select count(*) from paper_validation_recovery_decisions")) == 0
        )
        assert await db.scalar(text("select gate_status from trading_gates where id=1")) == "FROZEN"
