from decimal import Decimal as D
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.brokers.momentum_oco import AlpacaPaperOco
from app.config import settings
from app.services.momentum_protection import protect


@pytest.mark.parametrize(
    "failure", ["lost_ack", "crash_before_send", "rejected", "child_unknown", "aggregate"]
)
async def test_protection_recovery_on_fresh_worker_session(engine, monkeypatch, failure):
    from app.brokers import alpaca_paper as paper, postfill

    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "INSTALLATION_ID", "oco-test")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions.begin() as db:
        await db.execute(
            text(
                "insert into accounts(id,scope,type,name,sync_status) values ('a',:s,'TAXABLE','tester','SYNCED')"
            ),
            dict(s=settings.gate_scope),
        )
        await db.execute(
            text(
                "insert into trading_gates(environment,installation_id,gate_status) values ('test','oco-test','OPEN')"
            )
        )
    asset = str(uuid4())
    native = str(uuid4())
    orders = {}
    writes = []

    async def identity(account):
        assert account == native

    async def read(path, params):
        if path == "/orders:by_client_order_id":
            return orders[params["client_order_id"]].copy()
        assert params == dict(nested="true")
        return next(v.copy() for v in orders.values() if path == "/orders/" + v["id"])

    async def verify(terms, for_write):
        if for_write and failure == "crash_before_send":
            raise SystemExit("simulated process death")
        return 2

    async def respond(req):
        import json

        assert req.method == "POST" and str(req.url) == "https://paper-api.alpaca.markets/v2/orders"
        async with sessions() as db:
            assert await db.scalar(text("select count(*) from momentum_oco_attempts")) == 1
        wire = json.loads(req.content)
        writes.append(wire)
        if failure == "rejected":
            return httpx.Response(422)
        common = dict(
            asset_id=asset,
            qty=wire["qty"],
            symbol="EX",
            side="sell",
            time_in_force="gtc",
            extended_hours=False,
            status="new",
            filled_qty="0",
        )
        child = common | dict(type="stop", id=str(uuid4()), stop_price="95", limit_price=None)
        if failure == "child_unknown":
            child["status"] = "pending_new"
        orders[wire["client_order_id"]] = common | dict(
            type="limit",
            order_class="oco",
            client_order_id=wire["client_order_id"],
            limit_price="110",
            id=str(uuid4()),
            legs=[child],
        )
        if failure == "lost_ack":
            raise httpx.ReadTimeout("ACK lost")
        return httpx.Response(200, json={})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(respond), **kw)
    )
    monkeypatch.setattr(postfill, "enabled", lambda: None)
    monkeypatch.setattr(paper, "identity", identity)
    monkeypatch.setattr(paper, "read", read)
    args = dict(
        scope=settings.gate_scope,
        desk="a",
        parent="our-parent",
        execution="execution-001",
        asset=asset,
        symbol="EX",
        units=2,
        stop=D(95),
        target=D(110),
        tick=D(".01"),
        account=native,
        capability="AGGREGATE" if failure == "aggregate" else "PER_FILL",
        verify=verify,
        transport=AlpacaPaperOco(),
    )
    if failure == "crash_before_send":
        with pytest.raises(SystemExit):
            await protect(**args, sessions=sessions)
        from app.services.ticket_service import locked_gate

        async with sessions.begin() as db:
            assert await locked_gate(db, settings.gate_scope) == "FROZEN"
    else:
        assert await protect(**args, sessions=sessions) == (
            "PROTECTED" if failure == "aggregate" else "RECONCILE"
        )
    for _ in range(2):
        recovered = await protect(
            **args, sessions=async_sessionmaker(engine, expire_on_commit=False)
        )
        assert recovered == ("PROTECTED" if failure in {"lost_ack", "aggregate"} else "RECONCILE")
    if failure == "aggregate":
        assert (
            await protect(**(args | dict(execution="execution-002", units=3)), sessions=sessions)
            == "RECONCILE"
        )
    assert len(writes) == (0 if failure == "crash_before_send" else 1)
    async with sessions() as db:
        assert await db.scalar(text("select gate_status from trading_gates")) == "FROZEN"
        assert await db.scalar(text("select count(*) from alerts where severity='CRITICAL'")) >= 1


def test_partial_target_reconciles_reduced_sibling_to_owned_shares():
    from datetime import datetime, UTC
    from app.brokers.momentum_oco import reconcile_book, sell_pair

    bought, tp, sl, asset = (str(uuid4()) for _ in range(4))
    wire = sell_pair(
        account="a",
        leg=bought,
        execution="f1",
        asset=asset,
        symbol="EX",
        units=3,
        stop=D("95"),
        target=D("110"),
        tick=D(".01"),
    )

    def fill(order, ref, side, n):
        return dict(
            id=ref,
            order_id=order,
            activity_type="FILL",
            symbol="EX",
            side=side,
            qty=str(n),
            price="100",
            transaction_time=datetime.now(UTC).isoformat(),
        )

    parent = dict(
        id=bought, asset_id=asset, symbol="EX", side="buy", status="filled", filled_qty="3"
    )
    common = dict(
        asset_id=asset, symbol="EX", side="sell", time_in_force="gtc", extended_hours=False
    )
    stop = common | dict(id=sl, type="stop", qty="2", status="new", filled_qty="0", stop_price="95")
    target = common | dict(
        id=tp,
        type="limit",
        client_order_id=wire["client_order_id"],
        order_class="oco",
        limit_price="110",
        qty="3",
        status="partially_filled",
        filled_qty="1",
        legs=[stop],
    )
    entry = fill(bought, "f1", "buy", 3)
    sale = fill(tp, "s1", "sell", 1)
    args = dict(
        parent=parent,
        activities=[entry, sale, sale],
        owned=2,
        groups=[(["f1"], wire, target)],
        open_sell_ids=[tp, sl],
        asset=asset,
        capability="PER_FILL",
    )
    r = reconcile_book(**args)
    assert (r["protected"], r["owned"], r["sold"]) == (2, 2, 1)
    with pytest.raises(ValueError, match="FILL_UNKNOWN"):
        reconcile_book(**(args | dict(activities=[entry])))
    stop["qty"] = "3"
    with pytest.raises(ValueError, match="OVERSELL"):
        reconcile_book(**args)


async def test_multisession_partial_fills_target_and_settlement_persist(engine, monkeypatch):
    from datetime import datetime, timedelta
    from app.research import alt_mom as m, momentum_portfolio as port
    from app.services.momentum_replay_store import store
    from app.models.momentum import MomentumSessionLedger as Ledger
    from tests.research.test_momentum_portfolio import sample, following

    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "INSTALLATION_ID", "momentum-ledger")
    s = sample()
    base = s.days[0]
    first = base.model_copy(update=dict(tape=base.tape[:3], closingMarks={"other": D("114")}))
    second = following(first)
    at = datetime.combine(second.session, datetime.min.time(), m.ET).replace(hour=9, minute=30)
    second = second.model_copy(
        update=dict(
            tape=(
                port.Tick(
                    assetId="other", at=at, bid="150", ask="150.01", bidShares=2, askShares=2
                ),
            )
        )
    )
    third = following(second)
    result = port.replay(s.model_copy(update=dict(days=(first, second, third))))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    for _ in range(2):
        async with sessions.begin() as db:
            await store(db, result)
    async with sessions() as db:
        receipts = [
            (await db.get(Ledger, (settings.gate_scope, result["inputDigest"], d.session))).receipt
            for d in (first, second, third)
        ]
        assert await db.scalar(text("select count(*) from momentum_simulation_sessions")) == 3
    pos = receipts[0]["session"]["positionLedger"]["other"]
    assert pos["owned"] == pos["protectedQty"] == 2 and len(pos["protectionOrders"]) == 2
    (closed,) = [x for x in receipts[1]["events"] if x["state"] == "CLOSED"]
    assert D(closed["realizedNetUsd"]) == D("18.32") and closed["positionUnits"] == 0
    assert D(receipts[1]["session"]["unsettledProceeds"]) == D("244.76")
    assert D(receipts[2]["session"]["settledCash"]) == D("25018.32")
