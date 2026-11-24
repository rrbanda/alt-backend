import json
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.brokers.mechanical_reader import ReceiptReader
from app.research.decisions import digest
from app.services import mechanical_receipts as r
from app.services.mechanical_replay import pin_proposal

CLOSE = r.paper.stamp("2026-11-24T16:05:00-05:00")
NEXT = r.paper.stamp("2026-11-25T09:30:00-05:00")
PRE = NEXT - timedelta(minutes=4)


class MockPaper:
    def __init__(self, native, monkeypatch):
        self.native = native
        self.at = CLOSE
        self.status = 404
        self.error = dict(code=40410000, message="order not found")
        self.orders = []
        self.paths = []
        monkeypatch.setattr(r.settings, "ALPACA_EXPECTED_ACCOUNT_NUMBER", "fixture")

    def reader(self):
        transport = httpx.MockTransport(self.handle)
        reader = ReceiptReader.__new__(ReceiptReader)
        reader.client = httpx.AsyncClient(base_url=r.paper.PAPER + "/v2/", transport=transport)
        return reader

    def handle(self, req):
        assert req.method == "GET" and req.url.host == "paper-api.alpaca.markets"
        path = req.url.path.removeprefix("/v2")
        self.paths.append((path, dict(req.url.params)))
        if path == "/orders:by_client_order_id":
            return httpx.Response(self.status, json=self.error)
        if path == "/orders":
            body = self.orders
        elif path == "/clock":
            body = dict(is_open=False, timestamp=self.at.isoformat(), next_open=NEXT.isoformat())
        elif path == "/account":
            body = dict(
                id=self.native,
                account_number="fixture",
                cash="40000",
                buying_power="40000",
                equity="40000",
                currency="USD",
                status="ACTIVE",
                account_blocked=False,
                trade_suspended_by_user=False,
                trading_blocked=False,
            )
        elif path == "/positions":
            body = []
        elif path == "/account/activities":
            body = [
                dict(
                    id="credit",
                    date="2026-11-20",
                    status="executed",
                    activity_type="CSD",
                    currency="USD",
                    net_amount="40000",
                )
            ]
        elif path == "/account/configurations":
            body = {"suspend_trade": False}
        else:
            return httpx.Response(404, json=self.error)
        return httpx.Response(200, json=body)


@pytest.mark.parametrize(
    "status,body",
    [
        (401, {"code": 40410000, "message": "order not found"}),
        (429, {"code": 40410000, "message": "order not found"}),
        (404, {"code": 40410000, "message": "endpoint not found"}),
        (404, {"code": 40410000, "message": "order not found for pv-" + "b" * 40}),
        (404, {"code": "40410000", "message": "order not found"}),
        (503, {}),
        (302, {}),
    ],
)
async def test_only_exact_lookup_can_prove_not_found(monkeypatch, status, body):
    mock = MockPaper(str(uuid4()), monkeypatch)
    mock.status, mock.error = status, body
    reader = mock.reader()
    with pytest.raises(ValueError):
        await reader.parent("pv-" + "a" * 40)
    await reader.close()


async def test_nested_404_is_not_parent_absence(monkeypatch):
    mock = MockPaper(str(uuid4()), monkeypatch)
    client = "pv-" + "a" * 40
    mock.status, mock.error = 200, dict(id=str(uuid4()), client_order_id=client)
    reader = mock.reader()
    with pytest.raises(ValueError, match="PAPER_GET_UNVERIFIED"):
        await reader.parent(client)
    await reader.close()


async def test_echoed_client_exact_absence(monkeypatch):
    mock = MockPaper(str(uuid4()), monkeypatch)
    cid = "pv-" + "a" * 40
    mock.status, mock.error = 404, dict(code=40410000, message="order not found for " + cid)
    reader = mock.reader()
    try:
        assert await reader.parent(cid) is None
    finally:
        await reader.close()


async def setup_original(db, monkeypatch, native):
    settings = r.settings
    monkeypatch.setattr(settings, "ENVIRONMENT", "paper")
    monkeypatch.setattr(settings, "INSTALLATION_ID", "local-strategy-shadow")
    monkeypatch.setattr(settings, "MOMENTUM_VALIDATION_ACCOUNT_ID", native)
    policy = dict(
        advancePolicy=r.dated_trial.TERM,
        session="2026-11-24",
        strategyEnabled=False,
        procedureScope="mechanical",
        mode="PAPER",
        entryTiming="ALT_MOM_PAPER_RTH_0930_V1",
        issuerChannel="LOCAL_PODMAN_ADMIN",
        brokerEndpoint=r.paper.PAPER,
    )
    terms = dict(
        scope=settings.gate_scope,
        desk="desk",
        native=native,
        activation=digest(policy),
        order=dict(
            symbol="AAPL",
            kind="MECHANICAL",
            qty=1,
            asset=str(uuid4()),
            validFrom=r.dated_trial.OPEN.isoformat(),
            limit="100",
            stop="96",
            target="108",
            feeBound="0.1",
        ),
    )
    i = digest(terms)
    for query in (
        """insert into accounts(id,scope,type,name,sync_status,broker_account_ref,method,provider)
           values('desk',:s,'TAXABLE','fixture','SYNCED',:n,'BROKER_READ','ALPACA')""",
        """insert into standing_sleeves values(:s,'desk',:n,'{"externalAssets":[]}')""",
        """insert into standing_grants values(:g,:s,'desk',:n,0,'2026-11-23',
            '2026-11-24 14:31:00+00',cast(:p as jsonb),null,'DATED_MECHANICAL_PREFLIGHT_V1')""",
        """insert into paper_validation_gates values
           (:s,'desk',:n,0,now(),:g,'{}','PAPER_TEST_PAUSED')""",
        """insert into paper_validation_tickets(id,scope,desk,activation,generation,terms,
           expires,client_id) values (:i,:s,'desk',:g,0,cast(:t as jsonb),now(),:client)""",
        "insert into standing_probes values(:n,:g,:i)",
        "insert into paper_validation_epochs values(:s,0)",
    ):
        await db.execute(
            text(query),
            dict(
                g=digest(policy),
                p=json.dumps(policy),
                t=json.dumps(terms),
                client="pv-" + i[:40],
                i=i,
                s=terms["scope"],
                n=native,
            ),
        )
    from app.services.validation_timed_exit import POLICY

    due, cutoff = r.m.exit_window(NEXT.date())
    return i, terms | dict(
        original=i,
        order=terms["order"]
        | dict(
            validFrom=NEXT.isoformat(),
            cancelAt=(NEXT + timedelta(minutes=30)).isoformat(),
            exitPolicy=POLICY,
            side="buy",
            orderClass="bracket",
            tif="gtc",
            extendedHours=False,
            standingPricing="ATR14_2R",
            tick="0.01",
            timeExit=dict(
                side="sell",
                qty=1,
                extendedHours=False,
                orderType="limit",
                timeInForce="ioc",
                minPrice="0.01",
                allowMarketFallback=False,
                protectDuringPause=True,
                residual="ONE_ORIGINAL_PRICE_OCO",
                recoveryUntil=(cutoff + timedelta(minutes=5)).isoformat(),
                **{"from": due.isoformat(), "until": cutoff.isoformat()},
            ),
        ),
    )


async def set_fixture_db_clock(db, at):
    # This fixture controls DB time as well as host/broker time, without a
    # production clock override or insert permission on the timestamp columns.
    for table, col in (("claims", "started_at"), ("results", "recorded_at")):
        await db.execute(
            text(f"""ALTER TABLE mechanical_check_{table} ALTER COLUMN {col}
            SET DEFAULT timestamptz '{at.isoformat()}'""")
        )


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "wrong_account",
        "truncated",
        "preflight_503",
        "crash",
        "committed_entry_restart",
        "paired_exit",
        "original_gap",
        "cancel_fill_race",
        "lost_ioc_ack",
    ],
)
async def test_committed_chain_and_restart_with_restricted_login(engine, db, monkeypatch, fault):
    native = str(uuid4())
    old, proposal = await setup_original(db, monkeypatch, native)
    # Unique role on this fixture's localhost-only CREATEDB test cluster.
    role = "receipt_test_" + uuid4().hex
    monkeypatch.setattr(r, "WRITER", role)
    await db.execute(text(f"CREATE ROLE {role} LOGIN PASSWORD 'fixture'"))
    for stmt in (
        "GRANT SELECT ON ALL TABLES IN SCHEMA public TO ",
        "GRANT INSERT(original,phase,successor) ON mechanical_check_claims TO ",
        "GRANT INSERT(original,phase,ref,body,previous) ON mechanical_check_results TO ",
    ):
        await db.execute(text(stmt + role))
    await set_fixture_db_clock(db, CLOSE)
    await db.commit()
    login = create_async_engine(engine.url.set(username=role, password="fixture"))
    sessions = async_sessionmaker(login)
    mock = MockPaper(native, monkeypatch)

    async def capture(phase):
        return await r._capture(old, phase, sessions, mock.reader, lambda: mock.at)

    try:
        mock.at = CLOSE - timedelta(microseconds=1)
        with pytest.raises(ValueError, match="1605"):
            await capture("CLOSE")
        assert not mock.paths
        mock.at = CLOSE
        if fault in ("wrong_account", "truncated"):
            if fault == "wrong_account":
                mock.native = str(uuid4())
            else:
                mock.orders = [{}] * 500
            await capture("CLOSE")
            with pytest.raises(ValueError, match="NOT_CONSISTENT"):
                await r.verified(db, await r.context(db, old, "CLOSE"), "CLOSE")
            return
        close = await capture("CLOSE")
        assert await r.verified(db, await r.context(db, old, "CLOSE"), "CLOSE") == close
        assert [
            p.get("symbols") for path, p in mock.paths if path == "/orders" and p["status"] == "all"
        ] == [None, "AAPL"]
        with pytest.raises(DBAPIError):
            await capture("CLOSE")
        await pin_proposal(db, proposal)
        await set_fixture_db_clock(db, PRE)
        await db.commit()
        monkeypatch.setattr(r.settings, "PAPER_EXECUTOR_IMAGE", "sha256:" + "a" * 64)
        review = await r.owner_review(db, old)
        assert not review["authorized"] and review["terms"]["cashIncludingFees"] == "200.2"
        assert review["terms"]["closeReceipt"] == close and review["ref"] == digest(review["terms"])
        exit_cases = ("paired_exit", "original_gap", "cancel_fill_race", "lost_ioc_ack")
        if fault in ("committed_entry_restart", *exit_cases):
            # Only this fixture's administrator can set historical DB timestamps.
            await db.execute(
                text("""insert into mechanical_authority_v2
                (successor,ref,terms,close_ref,issued) values(:s,:r,cast(:b as jsonb),:c,:at)"""),
                dict(
                    s=digest(proposal),
                    r=review["ref"],
                    b=json.dumps(review["terms"]),
                    c=close,
                    at=CLOSE + timedelta(minutes=1),
                ),
            )
            await db.commit()
        mock.at = PRE
        monkeypatch.setattr(r.ws.updates, "connected", True)
        monkeypatch.setattr(r.ws.updates, "native", native)
        if fault == "crash":
            # A receipt writer committed CLAIM and died before collecting the book.
            async with sessions.begin() as d:
                await d.execute(
                    text("""insert into mechanical_check_claims(original,phase,successor)
                    values(:i,'PREFLIGHT',:s)"""),
                    dict(i=old, s=digest(proposal)),
                )
            with pytest.raises(DBAPIError):
                await capture("PREFLIGHT")
            with pytest.raises(ValueError, match="COMMITTED_RECEIPT_REQUIRED"):
                await r.chain(db, old, NEXT)
            return
        if fault == "preflight_503":
            mock.status = 503
        pre = await capture("PREFLIGHT")
        if fault == "preflight_503":
            b = await db.scalar(
                text("select body from mechanical_check_results where ref=:r"), dict(r=pre)
            )
            assert b["outcome"] == "BLOCKED" and b["reason"] == "PAPER_GET_UNVERIFIED"
            with pytest.raises(ValueError, match="NOT_CONSISTENT"):
                await r.chain(db, old, NEXT)
            return
        assert await r.chain(db, old, NEXT) == (close, pre)
        if fault in ("committed_entry_restart", *exit_cases):
            from app.services import mechanical_gateway as gateway
            from app.services.validation_exit_recovery import action

            ticket = digest(proposal)
            # Fixture role is deliberately not the actual owner-control login.
            with pytest.raises(ValueError, match="SEPARATE_SUCCESSOR_AUTHORITY_REQUIRED"):
                await gateway.handoff_check(db, old, ticket, NEXT)
            monkeypatch.setattr(gateway, "CONTROL", await db.scalar(text("select session_user")))
            assert not (await gateway.handoff_check(db, old, ticket, NEXT))["eligible"]
            client = "pv2-" + ticket[:40]

            async def claim(cmd, at):
                await db.execute(
                    text("""insert into mechanical_claims_v2
                    (successor,kind,client,command,preflight,claimed_at)
                    values(:s,:k,:cid,cast(:b as jsonb),:p,:at)"""),
                    dict(
                        s=ticket, k=cmd["kind"], cid=cmd["client"], b=json.dumps(cmd), p=pre, at=at
                    ),
                )

            entry = dict(
                kind="ENTRY", client=client, ticket=ticket, grant=review["ref"], preflight=pre
            )
            with pytest.raises(DBAPIError):
                async with db.begin_nested():
                    await claim(entry, NEXT + timedelta(minutes=1))
            await claim(entry, NEXT)
            await db.commit()
            with pytest.raises(DBAPIError):
                async with db.begin_nested():
                    await claim(entry, NEXT)
            await db.commit()

            if fault in exit_cases:
                from tests.tickets.paired_exit_fixture import restart_exit

                await restart_exit(engine, db, monkeypatch, mock, old, proposal, fault)
                return

            async def recovered():
                mock.at = NEXT
                return await gateway._recover(
                    old, ticket, async_sessionmaker(engine), mock.reader, lambda: NEXT
                )

            result = await recovered()
            assert "ENTRY_LOOKUP_UNRESOLVED" in result["receipt"]["blockers"] and result["latched"]
            legs = [str(uuid4()), str(uuid4())]
            await claim(action(ticket, "CANCEL_PAIR", legs), NEXT + timedelta(hours=6))
            ioc = action(ticket, "IOC", legs) | dict(floor="98")
            await claim(ioc, NEXT + timedelta(hours=6))
            await db.commit()
            result = await recovered()
            assert result["receipt"]["unknownSells"] == [ticket]
            assert result["receipt"]["lots"][ticket]["sellHold"] == "1"
            assert result["receipt"]["lots"][old]["sellHold"] == "0"
            assert (
                mock.paths.count(("/orders:by_client_order_id", {"client_order_id": ioc["client"]}))
                == 1
            )
            await claim(action(ticket, "RECOVERY_OCO", legs), NEXT + timedelta(hours=6, minutes=1))
            await db.commit()
            result = await recovered()
            assert result["receipt"]["lots"][ticket]["sellHold"] == "2"
            assert result["receipt"]["lots"][old]["sellHold"] == "0"
            return
        monkeypatch.setattr(r.dated_trial, "BOOT", "restarted")
        with pytest.raises(ValueError, match="INVALIDATED"):
            await r.chain(db, old, NEXT)
        async with sessions.begin() as d:
            with pytest.raises(DBAPIError):
                await d.execute(text("UPDATE mechanical_check_results SET ref='forged'"))
        # Misbound result/hash cannot satisfy verification even on a restored
        # database. Roll this fixture-only corruption back before teardown.
        await db.execute(
            text("ALTER TABLE mechanical_check_results DISABLE TRIGGER preserve_check")
        )
        await db.execute(
            text("""UPDATE mechanical_check_results SET body=body||'{"tamper": 1}'
                                 WHERE phase='PREFLIGHT'""")
        )
        with pytest.raises(ValueError, match="NOT_CONSISTENT"):
            await r.verified(db, await r.context(db, old, "PREFLIGHT"), "PREFLIGHT", close)
    finally:
        await login.dispose()
        await db.rollback()
        await db.execute(text(f"DROP OWNED BY {role}"))
        await db.execute(text(f"DROP ROLE {role}"))
        await db.commit()
