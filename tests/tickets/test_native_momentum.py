from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import settings
from app.research.alt_mom import ET
from app.services import native_equity as ledger
from app.services.momentum_lifecycle import next_step


def test_partial_bracket_requires_terminal_children_before_recovery():
    now = datetime(2026, 11, 23, 9, 59, tzinfo=ET)
    asset = str(uuid4())
    plan = dict(
        asset=asset,
        symbol="EX",
        scope="fixture",
        account="fixture",
        id="entry",
        approvedFrom=now,
        expires=now + timedelta(days=30),
        units=25,
        groupMode="NATIVE_BRACKET_V1",
        limit="100",
        stop="95",
        target="110",
        cancelAt=now + timedelta(minutes=1),
        session15=(now + timedelta(days=21)).date(),
    )
    common = dict(asset_id=asset, symbol="EX", qty="25", time_in_force="gtc", extended_hours=False)
    tp, sl = [
        common | dict(id=str(uuid4()), type=typ, side="sell", status="held", filled_qty="0")
        for typ in ("limit", "stop")
    ]
    tp["limit_price"] = "110"
    sl["stop_price"] = "95"
    parent = common | dict(
        id=str(uuid4()),
        type="limit",
        limit_price="100",
        side="buy",
        status="partially_filled",
        filled_qty="10",
        client_order_id="p",
        order_class="bracket",
        legs=[tp, sl],
    )
    fill = dict(
        id="fill",
        order_id=parent["id"],
        activity_type="FILL",
        side="buy",
        symbol="EX",
        qty="10",
        price="99.50",
        transaction_time=now.isoformat(),
    )
    claims = {"p": dict(kind="ENTRY", id="p")}
    book = dict(
        orders={"p": parent},
        owned=10,
        activities=[fill],
        workingIds=[parent["id"]],
        isOpen=True,
        clockAt=now,
        sessionClose=now.replace(hour=16, minute=0),
        earningsDue=False,
    )

    def step():
        return next_step(plan, book, claims, book["clockAt"])

    assert step() == ("BRACKET_PARTIAL_UNPROTECTED", None)
    book["clockAt"] = plan["cancelAt"]
    assert step()[1]["key"] == parent["id"]
    parent["status"] = "canceled"
    book["workingIds"] = []
    assert step() == ("BRACKET_CONTINGENCY_UNKNOWN", None)
    tp["status"] = sl["status"] = "canceled"
    kind, cmd = step()
    assert (kind, cmd["qty"], cmd["fills"]) == ("OCO", 10, ["fill"])
    parent["status"] = "filled"
    book["owned"] = 25
    fill["qty"] = parent["filled_qty"] = "25"
    tp["status"] = sl["status"] = "new"
    book["workingIds"] = [tp["id"], sl["id"]]
    assert step() == ("PROTECTED", None)
    sl["qty"] = "24"
    with pytest.raises(ValueError, match="COVERAGE_UNKNOWN"):
        step()


async def test_opening_and_missing_minute_persist_across_sessions(engine, monkeypatch):
    native = str(uuid4())
    for k, v in dict(
        MOMENTUM_NATIVE_ACCOUNT_ID=native,
        MOMENTUM_EXCLUDED_ACCOUNT_ID=str(uuid4()),
        INSTALLATION_ID="momentum-native-fixture",
        ENVIRONMENT="test",
        ALPACA_EXPECTED_ACCOUNT_NUMBER="test-only",
    ).items():
        monkeypatch.setattr(settings, k, v)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions.begin() as db:
        await db.execute(
            text("""insert into accounts(id,scope,type,name,sync_status,provider,method,broker_account_ref)
            values('desk',:s,'TAXABLE','fixture','SYNCED','ALPACA','BROKER_READ',:n)"""),
            dict(s=settings.gate_scope, n=native),
        )
        await db.execute(
            text("""insert into trading_gates(environment,installation_id,gate_status)
            values('test','momentum-native-fixture','CLOSED')""")
        )
    now = datetime(2026, 11, 23, 9, 29, tzinfo=ET)
    a = dict(
        id=native,
        account_number="test-only",
        created_at=now.isoformat(),
        status="ACTIVE",
        currency="USD",
        account_blocked=False,
        trading_blocked=False,
        trade_suspended_by_user=False,
        cash="25000",
        equity="25000",
        portfolio_value="25000",
        last_equity="25000",
        long_market_value="0",
        short_market_value="0",
        buying_power="50000",
    )
    h = dict(equity=[50000], timestamp=[int(now.timestamp())])
    funding = dict(
        id="funding",
        date="2026-11-23",
        activity_type="JNLC",
        currency="USD",
        status="executed",
        net_amount="25000",
    )

    async def read(path, *args, **kw):
        return {
            "/account": a,
            "/orders": [],
            "/account/activities": [funding],
            "/account/portfolio/history": h,
        }[path]

    async def obs(ref):
        assert ref == native
        return dict(account=a, native=native, orders=[], positions=[], start=now, end=now)

    kw = dict(sessions=sessions, read=read, observe_account=obs, clock=lambda: now)
    with pytest.raises(ValueError, match="CONFLICTING_OPENING_HISTORY"):
        await ledger.initialize("desk", **kw)
    h["equity"] = [25000]
    await ledger.initialize("desk", **kw)
    with pytest.raises(ValueError, match="BASELINE_ALREADY_EXISTS"):
        await ledger.initialize("desk", **kw)
    now += timedelta(minutes=1)
    assert (await ledger.record("desk", **kw))["marks"]["eligible"]
    now += timedelta(minutes=2)
    assert "FIRST_PARTY_MINUTE_MISSING" in (await ledger.record("desk", **kw))["marks"]["blockers"]
    now += timedelta(minutes=1)
    assert not (await ledger.record("desk", **kw))["marks"]["eligible"]
    async with sessions() as db:
        assert await db.scalar(text("select count(*) from momentum_native_minutes")) == 3
        assert await db.scalar(text("select gate_status from trading_gates")) == "CLOSED"
