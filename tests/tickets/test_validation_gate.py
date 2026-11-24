import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.auth import User
from app.config import settings
from app.research.decisions import digest
from app.services import validation_gate as v


from tests.tickets.standing_fixture import original  # noqa: F401


@pytest.fixture
async def rig(original, engine, monkeypatch):
    from alembic import command
    from alembic.config import Config
    import json
    from app.services import standing_grant as g

    factory, _, _, native, _ = original

    def migrate(cx):
        cfg = Config("alembic.ini")
        cfg.attributes["connection"] = cx
        command.upgrade(cfg, "head")

    async with engine.begin() as cx:
        await cx.run_sync(migrate)
    monkeypatch.setattr(settings, "MOMENTUM_STANDING_PAPER", True)
    scope = settings.gate_scope
    at = datetime.now(UTC)
    expires = at + timedelta(minutes=1)
    async with factory.begin() as db:
        policy = g.policy(scope, "testdesk", native, at)
        ref = digest(policy)
        await g.enable(
            db,
            User(settings.OWNER_SUBJECT, None, scope),
            policy,
            ref,
            now=at,
            snap=dict(
                native=native,
                at=at,
                reconciled=True,
                availableCash="40000",
                bookedCash="40000",
                accountEquity="40000",
                externalAssets=[],
                openOrderIds=[],
            ),
        )
        order = dict(
            kind="MECHANICAL",
            symbol="AAPL",
            asset="00000000-0000-4000-8000-000000000001",
            qty=1,
            limit="100",
            stop="95",
            target="110",
            feeBound="1",
            validFrom=at.isoformat(),
        )
        terms = dict(
            profile=v.PROFILE,
            authorizationMode=g.MODE,
            activation=ref,
            generation=0,
            scope=scope,
            desk="testdesk",
            native=native,
            order=order,
            expires=expires.isoformat(),
        )
        ident = digest(terms)
        kw = dict(ref=ref, expires=expires, ident=ident, terms=json.dumps(terms), n=native)
        await db.execute(
            text(
                "insert into paper_validation_gates select scope,desk,native,0,:expires,:ref,baseline,'PAPER_TEST_READY' from standing_sleeves"
            ),
            kw,
        )
        await db.execute(
            text(
                "insert into paper_validation_tickets(id,scope,desk,activation,generation,terms,expires) select :ident,scope,desk,:ref,0,cast(:terms as jsonb),:expires from standing_sleeves"
            ),
            kw,
        )
        await db.execute(text("insert into standing_probes values(:n,:ref,:ident)"), kw)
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
        client = await v.claim(db, "testdesk", n, i, at, b)
    async with factory.begin() as db:
        with pytest.raises(ValueError):
            await v.claim(db, "testdesk", n, i, at, b)
        await db.execute(
            text(
                "update trading_gates set gate_status='FROZEN' "
                "where installation_id='local-strategy-shadow'"
            )
        )
    async with factory.begin() as db:
        assert (
            await db.scalar(text("select state from paper_validation_gates"))
        ) == "PAPER_TEST_PAUSED"
        with pytest.raises(ValueError, match="STANDING_GATE_OR_ACCOUNT_CHANGED"):
            await v.claim(db, "testdesk", n, i, at, b)
        assert await v.managing(db, "testdesk", n) == [client]
        assert await db.scalar(text("select gate_status from trading_gates")) == "FROZEN"


async def test_handoff_requires_correlated_parent_read(rig):
    import json

    factory, native, at, ticket, book = rig
    async with factory.begin() as db:

        async def status():
            return await db.scalar(
                text("select handoff_status from paper_validation_handoff_status where id=:id"),
                {"id": ticket},
            )

        async def record(body):
            await db.execute(
                text("""insert into paper_validation_order_reads(ticket,evidence,body)
                     values(:id,:ref,cast(:body as jsonb))"""),
                {"id": ticket, "ref": digest(body), "body": json.dumps(body)},
            )

        assert await status() == "UNCLAIMED"
        client = await v.claim(db, "testdesk", native, ticket, at, book)
        parent = dict(
            client=client,
            parent=str(uuid4()),
            observedAt=at.isoformat(),
            state="new",
            filled="0",
            children=[],
        )
        for receipt in (
            {"state": "EXIT_PENDING", "reason": "HTTPException"},
            parent | {"client": "unrelated"},
            parent | {"parent": ""},
        ):
            await record(receipt)
            assert await status() == "UNKNOWN_IN_FLIGHT"
        await record(parent)
        await record({"state": "EXIT_PENDING", "reason": "TimeoutError"})
        assert await status() == "BROKER_ORDER_IDENTIFIED"


async def test_executor_commits_handoff_before_mock_broker_post(rig, engine, monkeypatch):
    from pathlib import Path

    import httpx
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app import validation_worker as worker

    f, n, at, ticket, book = rig
    async with f.begin() as db:
        client_id = await v.claim(db, "testdesk", n, ticket, at, book)
    async with engine.connect() as cx:
        await cx.execute(text("create role alt_paper_executor login noinherit"))
        for stmt in Path("scripts/standing_executor_acl.sql").read_text().split(";"):
            if stmt.strip():
                await cx.execute(text(stmt))
        await cx.execute(text("set local session authorization alt_paper_executor"))
        asset = str(uuid4())
        trace = worker.EntryTrace(ticket, asset=asset, factory=async_sessionmaker(cx))
        trace.recheck = lambda: None
        calls = []

        async def broker(req):
            calls.append((req.method, req.url.path))
            return httpx.Response(
                200, json=dict(order, id=str(uuid4()), asset_id=asset, status="new")
            )

        order = dict(
            client_order_id=client_id,
            symbol="AAPL",
            side="buy",
            type="limit",
            order_class="bracket",
            time_in_force="gtc",
            qty="1",
            limit_price="100",
            extended_hours=False,
        )
        http = httpx.AsyncClient(transport=httpx.MockTransport(broker))
        monkeypatch.setattr(worker.httpx, "AsyncClient", lambda **_: http)
        async with trace.observe():
            await worker._request(
                "POST",
                "",
                deadline=at + timedelta(minutes=1),
                recheck=lambda: None,
                entry_trace=trace,
                json=order,
            )
        assert calls == [("POST", "/v2/orders")]
        await cx.execute(text("reset session authorization"))
        assert (
            await cx.execute(
                text("""select outcome from paper_entry_diagnostics
                 where ticket=:i order by recorded_at"""),
                dict(i=ticket),
            )
        ).scalars().all() == ["SUBMISSION_OUTCOME_UNKNOWN", "SUBMITTED_ACKNOWLEDGED"]


async def test_lost_ack_then_late_broker_observation_updates_report(rig, engine, monkeypatch):
    import httpx
    from app import validation_worker as worker
    from app.services.validation_order_read import reconcile

    factory, native, at, ticket, book = rig
    monkeypatch.setattr(settings, "ALPACA_EXPECTED_ACCOUNT_NUMBER", "fixture-paper")
    cid = "pv-" + ticket[:40]
    oid = str(uuid4())
    sent = []

    async def sample():
        return book

    trace = worker.EntryTrace(ticket, factory=factory)

    async def fake(req):
        # Separate connection must see intent before even the fake HTTP call.
        async with factory() as db:
            sent.append(
                await db.scalar(
                    text(
                        "select client_id from paper_entry_diagnostics where stage='FINAL_CHECKS_HANDOFF_INTENT'"
                    )
                )
            )
        raise httpx.ReadTimeout("fixture lost ACK")

    http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    monkeypatch.setattr(worker.httpx, "AsyncClient", lambda **kw: http)
    monkeypatch.setattr(settings, "ALPACA_KEY_ID", "")
    monkeypatch.setattr(settings, "ALPACA_SECRET_KEY", "")

    async def lost_response(client, terms):
        await worker._request(
            "POST",
            "",
            json=dict(client_order_id=client),
            entry_trace=trace,
            recheck=lambda: None,
            deadline=at + timedelta(minutes=1),
        )

    with pytest.raises(httpx.ReadTimeout):
        async with trace.observe():
            await v.dispatch_once(
                factory,
                engine,
                "testdesk",
                native,
                ticket,
                sample=sample,
                send=lost_response,
                clock=lambda: at,
                trace=trace,
            )
    status = text("select handoff_status from paper_validation_handoff_status where id=:id")
    async with factory() as db:
        assert await db.scalar(status, {"id": ticket}) == "UNKNOWN_IN_FLIGHT"
        assert (
            await db.scalar(
                text("select outcome from paper_entry_diagnostics where stage='HTTP_NO_RESPONSE'")
            )
            == "SUBMISSION_OUTCOME_UNKNOWN"
        )

    async def broker_get(path, params=None):
        if path == "/account":
            return dict(id=native, account_number="fixture-paper")
        base = dict(id=oid, client_order_id=cid, asset_id="00000000-0000-4000-8000-000000000001")
        if path == "/orders:by_client_order_id":
            assert params == {"client_order_id": cid}
            return base
        assert path == "/orders/" + oid and params == {"nested": "true"}
        return base | dict(
            symbol="AAPL",
            side="buy",
            type="limit",
            order_class="bracket",
            time_in_force="gtc",
            extended_hours=False,
            qty="1",
            limit_price="100",
            status="new",
            filled_qty="0",
            legs=[],
        )

    async with factory.begin() as db:
        receipt = await reconcile(db, "testdesk", native, ticket, read=broker_get)
        assert receipt["filled"] == "0"
    async with factory() as db:
        assert await db.scalar(status, {"id": ticket}) == "BROKER_ORDER_IDENTIFIED"
    assert sent == [cid]


async def test_invalid_ticket_or_worker(rig, monkeypatch):
    factory, n, at, i, b = rig
    async with factory.begin() as db:
        with pytest.raises(ValueError):
            await v.claim(db, "testdesk", str(uuid4()), i, at, b)
        with pytest.raises(ValueError):
            await v.claim(db, "testdesk", n, i, at + timedelta(minutes=2), b)
        for change in [
            dict(quoteAt=at - timedelta(minutes=1)),
            dict(freeAccountCash="1"),
            dict(occupiedAssets=["00000000-0000-4000-8000-000000000001"]),
            dict(openAndReservedRisk="495"),
            dict(slots=5),
            dict(protected=False),
            dict(lossPaused=True),
        ]:
            with pytest.raises(ValueError):
                await v.claim(db, "testdesk", n, i, at, b | change)
        with monkeypatch.context() as patch:
            patch.setattr(settings, "TRADING_MODE", "LIVE")
            with pytest.raises(ValueError):
                await v.claim(db, "testdesk", n, i, at, b)
        with monkeypatch.context() as patch:
            patch.setattr(settings, "MOMENTUM_VALIDATION_WORKER", False)
            with pytest.raises(ValueError):
                await v.claim(db, "testdesk", n, i, at, b)
        await db.execute(text("update paper_validation_tickets set revoked=true"))
        with pytest.raises(ValueError):
            await v.claim(db, "testdesk", n, i, at, b)
        assert await v.managing(db, "testdesk", n) == []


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

    with pytest.raises(ValueError, match="STANDING_GATE_OR_ACCOUNT_CHANGED"):
        await v.dispatch_once(
            f, engine, "testdesk", n, i, sample=sample, send=forbidden, clock=lambda: at
        )
    async with f.begin() as db:
        assert await db.scalar(text("select generation from paper_validation_epochs")) == 1
        assert await db.scalar(text("select generation from paper_validation_tickets")) == 0
        assert (
            await db.scalar(text("select client_id from paper_validation_stop_recovery"))
            == "pv-" + i[:40]
        )


async def test_final_book_failure_is_distinct_from_unknown_transport(rig, engine, caplog):
    from app.validation_worker import EntryTrace

    factory, native, at, ticket, book = rig
    snapshots = iter([book])

    async def sample():
        if snap := next(snapshots, None):
            return snap
        raise ValueError("private fixture detail")

    async def forbidden(*_):
        pytest.fail("failed final sample reached transport")

    trace = EntryTrace(ticket, factory=factory)
    with pytest.raises(ValueError, match="private fixture detail"):
        async with trace.observe():
            await v.dispatch_once(
                factory,
                engine,
                "testdesk",
                native,
                ticket,
                sample=sample,
                send=forbidden,
                clock=lambda: at,
                trace=trace,
            )
    assert "final book failed before transport" in caplog.text
    assert "private fixture detail" not in caplog.text
    async with factory() as db:
        assert await v.managing(db, "testdesk", native) == ["pv-" + ticket[:40]]
        assert (
            await db.execute(text("select client_id,stage,outcome from paper_entry_diagnostics"))
        ).one() == ("pv-" + ticket[:40], "FINAL_BOOK", "BLOCKED_BEFORE_SUBMISSION")
        assert (
            await db.scalar(text("select handoff_status from paper_validation_handoff_status"))
            == "UNKNOWN_IN_FLIGHT"
        )


async def test_stop_serializes_with_handoff_and_restart_after_unknown_ack(rig, engine, caplog):
    f, n, at, i, b = rig
    inside, finish = asyncio.Event(), asyncio.Event()
    sent = []

    async def sample():
        return b

    async def transport(cid, terms):
        assert terms["generation"] == 0
        sent.append(cid)
        inside.set()
        await finish.wait()
        raise TimeoutError("fixture lost ACK")

    async def dispatch():
        return await v.dispatch_once(
            f, engine, "testdesk", n, i, sample=sample, send=transport, clock=lambda: at
        )

    writer = asyncio.create_task(dispatch())
    await asyncio.wait_for(inside.wait(), 3)
    # A different worker process on the same DB cannot enter either fence
    # while the parent send callback is in flight (even after claim commit).
    import os
    import sys

    probe = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        """
import asyncio, asyncpg, os
async def main():
    c = await asyncpg.connect(os.environ['FIXTURE_DSN'])
    try:
        for k in ('pv-submit:'+os.environ['SCOPE'], 'pv-exit:'+os.environ['NATIVE']+':00000000-0000-4000-8000-000000000001'):
            assert not await c.fetchval('select pg_try_advisory_lock(hashtextextended($1,0))', k)
    finally:
        await c.close()
asyncio.run(main())
""",
        env=os.environ
        | dict(
            FIXTURE_DSN=engine.url.set(drivername="postgresql").render_as_string(
                hide_password=False
            ),
            SCOPE=settings.gate_scope,
            NATIVE=n,
        ),
    )
    assert await asyncio.wait_for(probe.wait(), 2) == 0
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
    assert "send callback failed; reconcile exact ID" in caplog.text
    await stopping
    with pytest.raises(ValueError):
        await dispatch()
    async with f.begin() as db:
        assert sent == await v.managing(db, "testdesk", n) == ["pv-" + i[:40]]
        assert await db.scalar(text("select count(*) from paper_validation_stop_recovery")) == 1
        assert (
            await db.scalar(text("select handoff_status from paper_validation_handoff_status"))
            == "UNKNOWN_IN_FLIGHT"
        )
