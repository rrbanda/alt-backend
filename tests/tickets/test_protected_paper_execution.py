from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.brokers import alpaca_paper, postfill
from app.config import settings
from app.models.ticket import EnrolledSigner
from app.services import postfill_engine
from app.services import protected_test as probe
from app.services.ticket_service import canonical_manifest


async def seeded_book(engine, monkeypatch, environment):
    for k, v in dict(
        INSTALLATION_ID="paper-conformance-fixture",
        ENVIRONMENT=environment,
        BOT_MODE="PAPER",
        OWNER_SUBJECT="test-owner",
        POSTFILL_PAPER_ENABLED=True,
        PROTECTED_TEST_MAX_USD=D(100),
    ).items():
        monkeypatch.setattr(settings, k, v)
    user = SimpleNamespace(scope=settings.gate_scope, id=settings.OWNER_SUBJECT)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    signer = Ed25519PrivateKey.generate()
    async with factory.begin() as db:
        for sql in [
            "insert into trading_gates(environment,installation_id,gate_status) values (:env,'paper-conformance-fixture','OPEN')",
            """insert into accounts(id,scope,type,name,sync_status,provider,method,broker_account_ref)
            values('a',:s,'TAXABLE','offline','SYNCED','ALPACA','BROKER_READ','native')""",
            """insert into mandates(id,scope,revision,targets,drift_threshold_pct,confirmed_at,confirmed_by,desk_terms)
            values('m',:s,1,'{}',5,now(),'test-owner','{"accountIds":["a"],"cashReserveUsd":"0"}')""",
            """insert into book_snapshots(id,scope,account_id,source_id,file_digest,snapshot_type,
            as_of_utc,received_utc,effective_utc,matched,control_total)
            values('b',:s,'a','fixture','hash','FULL',now(),now(),now(),true,10000)""",
            """insert into risk_snapshots(id,scope,as_of_utc,equity_usd,household_equity_usd,risk_fraction,
            funded_account_id,gross_exposure_usd,funding_evidence_ref,settled_cash_usd,remaining_heat_usd,
            sector_caps,existing_sector_usd,pending_reserves)
            values('r',:s,now(),10000,10000,0.005,'a',0,'offline-funding',10000,500,
            '{"TECH":"0.05"}','{"TECH":"0"}','{"TECH":"0"}')""",
        ]:
            await db.execute(text(sql), {"s": user.scope, "env": environment})
        db.add(
            EnrolledSigner(
                key_id="key",
                actor=user.id,
                scope=user.scope,
                public_key_hex=signer.public_key().public_bytes_raw().hex(),
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
    return factory, user, signer


async def test_http_preview_authorize_and_recover_receipt(engine, monkeypatch, open_session_calendar):
    import asyncio, json, os, secrets, socket, sys, time
    from hashlib import sha256
    from jose import jwt

    factory, user, signer = await seeded_book(engine, monkeypatch, "paper")
    secret = secrets.token_urlsafe(40)
    now = int(time.time())
    token = jwt.encode(
        dict(
            sub=user.id,
            scope=user.scope,
            mode="PAPER",
            iss="desk",
            aud="backend",
            iat=now,
            exp=now + 240,
        ),
        secret,
        algorithm="HS256",
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--fd",
            str(sock.fileno()),
            "--no-access-log",
            "--log-level",
            "error",
            pass_fds=(sock.fileno(),),
            env={
                **os.environ,
                "DATABASE_URL": engine.url.render_as_string(hide_password=False),
                "ENVIRONMENT": "paper",
                "TRADING_MODE": "PAPER",
                "BOT_MODE": "PAPER",
                "PAPER_AUTO_APPROVE": "false",
                "INSTALLATION_ID": "paper-conformance-fixture",
                "OWNER_SUBJECT": user.id,
                "PROTECTED_TEST_MAX_USD": "100",
                "POSTFILL_PAPER_ENABLED": "true",
                "DESK_ASSERTION_SECRET": secret,
                "DESK_ISSUER": "desk",
                "DESK_AUDIENCE": "backend",
                "ALPACA_KEY_ID": "",
                "ALPACA_SECRET_KEY": "",
            },
        )
        try:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}/api/v1/", trust_env=False
            ) as c:
                async with asyncio.timeout(10):
                    while True:
                        try:
                            await c.get("protected-paper-orders/preview")
                            break
                        except httpx.ConnectError:
                            await asyncio.sleep(0.03)

                def hdr(key):
                    return {"Authorization": "Bearer " + token, "Idempotency-Key": key}

                payload = dict(
                    accountId="a",
                    assetId=str(uuid4()),
                    symbol="EX",
                    limitUsd="82",
                    stopUsd="75",
                    maxFeeUsd="1",
                )
                route = "protected-paper-orders/preview"
                assert (await c.post(route, json=payload)).status_code == 401
                preview = await c.post(route, json=payload, headers=hdr("preview"))
                assert preview.status_code == 200, preview.text
                p = preview.json()
                assert (await c.post(route, json=payload, headers=hdr("preview"))).json() == p
                assert (
                    await c.post(route, json=payload | {"limitUsd": "80"}, headers=hdr("preview"))
                ).status_code == 409
                async with factory() as db:
                    assert await db.scalar(text("select count(*) from tickets")) == 0
                raw = p["canonicalManifest"].encode()
                assert (
                    sha256(raw).hexdigest() == p["manifestDigest"]
                    and json.loads(raw)["signal"] is None
                )
                route = "protected-paper-orders/authorize"
                h = hdr(p["ticketId"])
                approval = dict(
                    previewKey="preview", enrolledKeyId="key", signatureHex=signer.sign(raw).hex()
                )
                assert (
                    await c.post(route, json=approval | {"signatureHex": "00" * 64}, headers=h)
                ).status_code == 403
                assert (await c.post(route, json=approval, headers=hdr("wrong"))).status_code == 409
                replies = await asyncio.gather(
                    *(c.post(route, json=approval, headers=h) for _ in range(2))
                )
                assert all(r.status_code == 202 for r in replies), [r.text for r in replies]
                assert replies[0].json() == replies[1].json()
                accepted = replies[0].json()
                assert (accepted["ticketId"], accepted["state"]) == (p["ticketId"], "PENDING")
                receipt = (
                    await c.get(accepted["receiptUrl"].removeprefix("/api/v1/"), headers=h)
                ).json()
                assert receipt["state"] == "PENDING" and receipt["brokerOrderId"] is None
                async with factory() as db:
                    for table in (
                        "tickets",
                        "reservations",
                        "ticket_claims",
                        "managed_entries",
                        "order_wal_events",
                    ):
                        assert await db.scalar(text("select count(*) from " + table)) == 1
                # Keep the API socket/client alive across independent worker transactions.
                # Only the broker boundary is synthetic; neither the client nor the desk
                # can advance the ticket projection or manufacture a protection receipt.
                from app import postfill_worker

                orders, fills = {}, []

                async def send(terms, *, prewrite=None):
                    if prewrite:
                        await prewrite()
                    cid = terms["clientId"]
                    assert cid not in orders
                    orders[cid] = postfill.payload(terms) | dict(
                        id=str(uuid4()),
                        asset_id=payload["assetId"],
                        status="new",
                        filled_qty="0",
                        updated_at=datetime.now(UTC).isoformat(),
                    )
                    raise httpx.ReadTimeout("simulated lost broker acknowledgment")

                async def lookup(terms):
                    return orders[terms["clientId"]]

                async def read(path, *args, **kw):
                    if path == "/account/activities/FILL":
                        return fills.copy()
                    if path == "/positions":
                        return (
                            [dict(asset_id=payload["assetId"], qty="1", side="long")]
                            if fills
                            else []
                        )
                    if path == "/orders":
                        return [r for r in orders.values() if r["status"] == "new"]
                    pytest.fail("Unexpected broker read: " + path)

                async def no_strategy(*args, **kw):
                    pytest.fail("Independent worker evaluated strategy")

                monkeypatch.setattr(postfill, "send", send)
                monkeypatch.setattr(postfill, "lookup", lookup)
                monkeypatch.setattr(postfill, "enabled", lambda: None)
                monkeypatch.setattr(alpaca_paper, "read", read)
                monkeypatch.setattr(postfill_worker, "consume_one", no_strategy)
                await postfill_worker.cycle(sessions=factory)
                assert len(orders) == 1
                parent = next(iter(orders.values()))
                stamp = datetime.now(UTC).isoformat()
                parent.update(status="filled", filled_qty="1", updated_at=stamp)
                fills.append(
                    dict(
                        id="test:exec",
                        activity_type="FILL",
                        order_id=parent["id"],
                        symbol=payload["symbol"],
                        qty="1",
                        price="80",
                        side="buy",
                        transaction_time=stamp,
                    )
                )
                for _ in range(3):
                    await postfill_worker.cycle(sessions=factory)
                final = (
                    await c.get(accepted["receiptUrl"].removeprefix("/api/v1/"), headers=h)
                ).json()
                assert (
                    final["brokerOrderId"] == parent["id"] and D(final["verifiedFilledUnits"]) == 1
                )
                assert final["protectionStatus"] == "CONFIRMED"
                assert len(orders) == 2
                stop = list(orders.values())[1]
                assert (stop["side"], stop["type"], stop["time_in_force"], D(stop["qty"])) == (
                    "sell",
                    "stop",
                    "gtc",
                    1,
                )
        finally:
            proc.terminate()
            await proc.wait()


async def test_paper_buy_reaches_ownership_check_with_concentrated_inventory(monkeypatch):
    """Grant-based terms lack the inventory digest used on independent tickets."""
    now = datetime.now(UTC)

    async def read(path, *args, **kwargs):
        if path == "/account":
            return dict(
                status="ACTIVE",
                currency="USD",
                equity="10000",
                trading_blocked=False,
                account_blocked=False,
                trade_suspended_by_user=False,
            )
        if path == "/clock":
            return dict(
                is_open=True,
                timestamp=now.isoformat(),
                next_close=(now + timedelta(hours=2)).isoformat(),
            )
        if path == "/positions":
            return [dict(asset_id="unrelated", market_value="9900")]
        assert path == "/orders"
        return [dict(asset_id="target")]

    monkeypatch.setattr(postfill, "enabled", lambda: None)
    monkeypatch.setattr(alpaca_paper, "check_identity", lambda *_: None)
    monkeypatch.setattr(alpaca_paper, "read", read)
    with pytest.raises(ValueError, match="Exclusive instrument ownership required"):
        await postfill.send(
            dict(role="ENTRY", account="test", asset="target"),
            prewrite=lambda: pytest.fail("unexpected dispatch"),
        )


async def unrelated_book(db, asset):
    await db.execute(
        text("""update risk_snapshots set gross_exposure_usd=200,
        existing_sector_usd='{"TECH":"200"}',settled_cash_usd=9800""")
    )

    await db.execute(
        text("""insert into holdings(id,scope,account_id,instrument_id,quantity,
        cost_basis,as_of_utc,source_id) select 'other',scope,account_id,:asset,2,100,as_of_utc,id
        from book_snapshots"""),
        {"asset": asset},
    )


@pytest.mark.parametrize("fault", ["held_target", "sector_full", "no_cash", "missing_inventory"])
async def test_shared_book_blocks_unfunded_or_owned_asset(engine, monkeypatch, fault):
    factory, user, _ = await seeded_book(engine, monkeypatch, "test")
    target = str(uuid4())
    async with factory.begin() as db:
        await unrelated_book(db, target if fault == "held_target" else str(uuid4()))
        if fault == "sector_full":
            await db.execute(text("""update risk_snapshots set sector_caps='{"TECH":"0.02"}'"""))
        if fault == "no_cash":
            await db.execute(text("update risk_snapshots set settled_cash_usd=0"))
        if fault == "missing_inventory":
            await db.execute(text("delete from holdings"))
        with pytest.raises(HTTPException) as exc:
            await probe.prepare(db, user, "a", target, "EX", D("82"), D("75"), D("1"))
        assert exc.value.detail["error"] in {"UNRECONCILED_FUNDED_BOOK", "CAPACITY_EXHAUSTED"}
        assert await db.scalar(text("select count(*) from tickets")) == 0


@pytest.mark.parametrize(
    "revoke,book_mode",
    [
        (True, "empty"),
        (False, "empty"),
        (True, "shared"),
        (False, "shared"),
        (False, "target_appeared"),
        (False, "changed_qty"),
        (False, "new_order"),
        (False, "broker_balance"),
        (False, "buying_power_dropped"),
        (False, "other_over_cap"),
    ],
)
async def test_independent_protected_ticket_needs_no_strategy_and_honors_last_moment_revocation(
    engine, monkeypatch, revoke, book_mode, open_session_calendar
):
    factory, user, signer = await seeded_book(engine, monkeypatch, "test")
    other = str(uuid4())
    async with factory.begin() as db:
        if book_mode != "empty":
            await unrelated_book(db, other)
        balance_mode = book_mode in {"broker_balance", "buying_power_dropped"}
        if balance_mode:
            monkeypatch.setattr(settings, "PROTECTED_TEST_ALPACA_BALANCES", True)
            await db.execute(text("update risk_snapshots set settled_cash_usd=NULL"))
            await db.execute(
                text(
                    """update mandates set desk_terms='{"accountIds":["a"],"cashReserveUsd":"10"}'"""
                )
            )

            async def balance_read(path, **kwargs):
                if path == "/positions":
                    return [dict(market_value="200")]
                assert path == "/account"
                return dict(
                    id="native",
                    cash="9800",
                    buying_power="93",
                    equity="10000",
                    status="ACTIVE",
                    currency="USD",
                    trading_blocked=False,
                    account_blocked=False,
                    trade_suspended_by_user=False,
                )

            monkeypatch.setattr(alpaca_paper, "read", balance_read)
            monkeypatch.setattr(
                alpaca_paper, "check_identity", lambda row, ref: row["id"] == ref or pytest.fail()
            )
        t, leg = await probe.prepare(db, user, "a", str(uuid4()), "EX", D("82"), D("75"), D("1"))
        frozen = canonical_manifest(t, [leg])
        assert (b'"unrelatedInventoryDigest":' in frozen) == (book_mode != "empty")
        assert b'"signal":null' in frozen and b'"strategy":null' in frozen
        assert b'"quotePolicy":"IEX_REGULAR_V1"' in frozen
        assert (b'"settlement":"UNKNOWN"' in frozen) == balance_mode
        with pytest.raises(HTTPException):
            await probe.authorize(db, user, t, leg, D("1"), "key", signer.sign(frozen + b"!").hex())
        await probe.authorize(db, user, t, leg, D("1"), "key", signer.sign(frozen).hex())
    submitted = []
    native = {}
    fills = []

    clock = datetime.now(UTC)

    async def read(path, *args, **kwargs):
        if path == "/account":
            return dict(
                account_number="test",
                equity="10000",
                cash="9800",
                buying_power="92.99" if book_mode == "buying_power_dropped" else "93",
                id=leg.broker_account_ref,
                status="ACTIVE",
                currency="USD",
                account_blocked=False,
                trading_blocked=False,
                trade_suspended_by_user=False,
            )
        if path == "/clock":
            return dict(
                is_open=True,
                timestamp=clock.isoformat(),
                next_close=(clock + timedelta(hours=1)).isoformat(),
            )
        if path == "/positions":
            rows = (
                [
                    dict(
                        asset_id=other,
                        qty="3" if book_mode == "changed_qty" else "2",
                        side="long",
                        market_value="1500.01" if book_mode == "other_over_cap" else "200",
                    )
                ]
                if book_mode != "empty"
                else []
            )
            if fills or book_mode == "target_appeared":
                rows.append(dict(asset_id=t.instrument_id, qty="1", side="long", market_value="82"))
            return rows
        if path == "/orders":
            if book_mode == "new_order":
                return [dict(asset_id=t.instrument_id, side="buy", status="new")]
            return [r.copy() for r in native.values() if r["status"] == "new"]
        if path == "/orders:by_client_order_id":
            return native[args[0]["client_order_id"]].copy()
        if path == "/account/activities/FILL":
            return fills + fills
        if path.startswith("/assets/"):
            return dict(
                id=t.instrument_id,
                symbol="EX",
                status="active",
                tradable=True,
                **{"class": "us_equity"},
            )
        assert path == "/stocks/EX/quotes/latest" and args[0] == {"feed": "iex"}
        if revoke:
            async with factory.begin() as db:
                (await db.get(EnrolledSigner, "key")).revoked = True
        return dict(
            symbol="EX",
            quote={
                "bp": "80",
                "ap": "80.01",
                "bx": "V",
                "ax": "V",
                "bs": 1,
                "as": 1,
                "c": ["R"],
                "t": clock.isoformat(),
            },
        )

    async def respond(req):
        import json

        assert str(req.url) == "https://paper-api.alpaca.markets/v2/orders" and req.method == "POST"
        submitted.append(json.loads(req.content))
        wire = submitted[-1]
        assert wire["client_order_id"] not in native
        native[wire["client_order_id"]] = wire | dict(
            id=str(uuid4()),
            asset_id=t.instrument_id,
            status="new",
            filled_qty="0",
            updated_at=datetime.now(UTC).isoformat(),
        )
        raise httpx.ReadTimeout("simulated lost ACK")

    monkeypatch.setattr(postfill, "enabled", lambda: None)
    monkeypatch.setattr(alpaca_paper, "read", read)
    monkeypatch.setattr(
        alpaca_paper,
        "check_identity",
        lambda row, ref: ref if row["id"] == ref else pytest.fail("wrong account"),
    )
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(respond), **kw)
    )
    await postfill_engine.start_entry(leg.id, sessions=factory)
    await postfill_engine.start_entry(leg.id, sessions=factory)
    assert len(submitted) == (
        1
        if not revoke and book_mode in {"empty", "shared", "broker_balance", "other_over_cap"}
        else 0
    )
    if submitted:
        wire = submitted[0]
        assert (wire["side"], wire["type"], wire["time_in_force"], wire["client_order_id"]) == (
            "buy",
            "limit",
            "day",
            leg.id,
        )
        parent = native[leg.id]
        stamp = datetime.now(UTC).isoformat()
        parent.update(status="filled", filled_qty="1", updated_at=stamp)
        fills.append(
            dict(
                id="test-execution",
                activity_type="FILL",
                order_id=parent["id"],
                symbol="EX",
                qty="1",
                price="80.01",
                side="buy",
                transaction_time=stamp,
            )
        )
        await postfill_engine.reconcile(leg.id, sessions=factory)
        await postfill_engine.reconcile(leg.id, sessions=factory)
        await postfill_engine.reconcile(leg.id, sessions=factory)
        assert len(submitted) == 2
        assert submitted[1]["symbol"] == "EX" and D(submitted[1]["qty"]) == 1
        assert (submitted[1]["side"], submitted[1]["type"], submitted[1]["time_in_force"]) == (
            "sell",
            "stop",
            "gtc",
        )
        async with factory() as db:
            from app.services.trade_receipts import receipt

            result = await receipt(db, user, t.id)
            assert (
                "ALPACA_PAPER_BALANCES_SETTLEMENT_UNKNOWN" in result["reasonCodes"]
            ) == balance_mode
            assert (
                result["brokerOrderId"] == parent["id"]
                and result["protectionStatus"] == "CONFIRMED"
            )
    async with factory() as db:
        assert await db.scalar(text("select count(*) from scan_runs")) == 0
        assert await db.scalar(text("select count(*) from signals")) == 0
        assert await db.scalar(text("select count(*) from reservations where status='ACTIVE'")) == 1
