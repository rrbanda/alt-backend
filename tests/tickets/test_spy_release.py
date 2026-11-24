"""Role-separated smoke lifecycle on disposable PostgreSQL; broker I/O is a fixture."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.services import spy_smoke as m
from tests.tickets.standing_fixture import original  # noqa: F401


@pytest.mark.parametrize("mode", ["fill_exit", "lost_ack", "cancel", "cancel_race"])
async def test_direct_roles_restart_and_halt(engine, original, monkeypatch, mode):
    _, _, _, native, _ = original
    desk = "testdesk"
    asset = str(uuid4())
    clock = [datetime.now(UTC)]

    def migrate(cx):
        cfg = Config("alembic.ini")
        cfg.attributes["connection"] = cx
        command.upgrade(cfg, "head")

    async with engine.begin() as cx:
        await cx.run_sync(migrate)
        await cx.execute(
            text("insert into standing_sleeves values(:s,:d,:n,'{}')"),
            dict(s=m.s.gate_scope, d=desk, n=native),
        )
        for r in ("control", "executor", "reader"):
            await cx.execute(
                text("create role alt_paper_" + r + " login password 'fixture' noinherit")
            )
        for file in ("standing_control_acl.sql", "standing_executor_acl.sql", "spy_smoke_acl.sql"):
            for sql in Path("scripts", file).read_text().split(";"):
                if sql.strip():
                    await cx.execute(text(sql))
    control, executor = [
        create_async_engine(engine.url.set(username="alt_paper_" + r, password="fixture"))
        for r in ("control", "executor")
    ]
    try:
        monkeypatch.setattr(m.s, "MOMENTUM_STANDING_PAPER", True)
        monkeypatch.setattr(m.s, "PAPER_EXECUTOR_IMAGE", "sha256:" + "a" * 64)
        monkeypatch.setattr(m.s, "BOT_MODE", "DISABLED")
        monkeypatch.setattr(m.s, "MOMENTUM_VALIDATION_WORKER", False)
        monkeypatch.setattr(m, "now", lambda: clock[0])
        base = dict(bookedCash="80000", start=clock[0], activities=[], positions=[], orders=[])

        async def validate(*_):
            return "old", asset, D("700"), base, clock[0], clock[0] + timedelta(hours=1)

        monkeypatch.setattr(m, "validate", validate)
        async with async_sessionmaker(control).begin() as db:
            b = await m.terms(db, desk)
            ref = m.digest(b)
            assert not await db.scalar(
                text("select has_any_column_privilege('spy_smoke_events','INSERT')")
            )
            with pytest.raises(ValueError):
                await m.check(db, b | dict(session="2000-01-01"))
            await m.approve(db, b, ref)
        monkeypatch.setattr(m, "engine", executor)
        monkeypatch.setattr(m, "sessions", async_sessionmaker(executor))
        monkeypatch.setattr(m.s, "BOT_MODE", "PAPER")
        monkeypatch.setattr(m.s, "MOMENTUM_VALIDATION_WORKER", True)
        monkeypatch.setattr(m.p, "configured", lambda: None)
        async with async_sessionmaker(executor).begin() as db:
            await m.verify(db)
            assert not await db.scalar(
                text("select has_any_column_privilege('spy_smoke_approval','INSERT,UPDATE')")
            )
            with pytest.raises(DBAPIError):
                async with db.begin_nested():
                    await db.execute(
                        text("insert into spy_smoke_approval(native,ref,body) values('x','y','{}')")
                    )
        cid = "spy-" + ref[:40]
        parent = {}
        fills = []
        calls = []

        async def send(method, path, **kw):
            calls.append(method)
            if method == "POST":
                async with async_sessionmaker(engine)() as db:
                    assert (
                        await db.scalar(
                            text("select body->>'client' from spy_smoke_events where event='ENTRY'")
                        )
                        == cid
                    )
                w = kw["json"]
                assert (
                    w["symbol"] == "SPY"
                    and w["qty"] == "1"
                    and w["client_order_id"] == cid
                    and w["time_in_force"] == "gtc"
                )
                common = dict(
                    asset_id=asset,
                    symbol="SPY",
                    qty="1",
                    extended_hours=False,
                    time_in_force="gtc",
                    filled_qty="0",
                )
                legs = [
                    common | dict(id=str(uuid4()), status="held", side="sell", type=k, **extra)
                    for k, extra in [
                        ("stop", dict(stop_price=w["stop_loss"]["stop_price"])),
                        ("limit", dict(limit_price=w["take_profit"]["limit_price"])),
                    ]
                ]
                parent.update(
                    common
                    | w
                    | dict(
                        id=str(uuid4()), legs=legs, status="new", submitted_at=clock[0].isoformat()
                    )
                )
                if mode == "lost_ack":
                    raise TimeoutError
            else:
                assert path == "/" + parent["id"] and parent["filled_qty"] == "0"
                parent["status"] = "canceled"
                for k in parent["legs"]:
                    k["status"] = "canceled"
                if mode == "cancel_race":
                    fill(parent, b["limit"])

        def fill(o, px):
            o.update(status="filled", filled_qty="1")
            fills.append(
                dict(
                    activity_type="FILL",
                    id=str(uuid4()),
                    order_id=o["id"],
                    qty="1",
                    price=px,
                    symbol="SPY",
                    side=o["side"],
                    transaction_time=clock[0].isoformat(),
                )
            )

        class Reader:
            async def __call__(self, path):
                return {"id": native, "account_number": m.s.ALPACA_EXPECTED_ACCOUNT_NUMBER}

            async def parent(self, key):
                assert key == cid
                return deepcopy(parent) or None

            async def close(self):
                pass

        async def sample(n):
            assert n == native
            qty = sum(1 if f["side"] == "buy" else -1 for f in fills)
            return base | dict(
                activities=fills.copy(),
                bookedCash=str(
                    D("80000")
                    + sum(D(f["price"]) * (1 if f["side"] == "sell" else -1) for f in fills)
                ),
                positions=[dict(symbol="SPY", asset_id=asset, side="long", qty="1")] if qty else [],
                orders=[deepcopy(r) for r in [parent, *parent["legs"]] if r["status"] == "new"],
            )

        monkeypatch.setattr(m, "request", send)
        monkeypatch.setattr(m, "ReceiptReader", Reader)
        monkeypatch.setattr(m, "account_sample", sample)
        if mode == "lost_ack":
            with pytest.raises(TimeoutError):
                await m.cycle()
            await executor.dispose()
            await m.cycle()
        else:
            await asyncio.gather(m.cycle(), m.cycle())
        assert calls == ["POST"]
        if mode.startswith("cancel"):
            clock[0] += timedelta(seconds=121)
            await m.cycle()
            if mode == "cancel_race":
                with pytest.raises(ValueError, match="UNPROTECTED"):
                    await m.cycle()
                await m.incident("UNPROTECTED_SPY_POSITION")
                await m.incident("UNPROTECTED_SPY_POSITION")
                async with async_sessionmaker(engine)() as db:
                    assert (
                        await db.scalar(
                            text("select generation from paper_validation_epochs where scope=:s"),
                            {"s": m.s.gate_scope},
                        )
                        == 1
                    )
                    assert (
                        await db.scalar(
                            text(
                                "select count(*) from alerts where alert_type='SPY_SMOKE_HALTED' and severity='CRITICAL'"
                            )
                        )
                        == 1
                    )
            else:
                assert await m.cycle()
            assert calls == ["POST", "DELETE"]
        else:
            fill(parent, b["limit"])
            for leg in parent["legs"]:
                leg["status"] = "new"
            await m.cycle()
            await executor.dispose()
            async with async_sessionmaker(engine)() as db:
                assert (
                    await db.scalar(
                        text(
                            "select count(*) from spy_smoke_events where body->>'state'='PROTECTED'"
                        )
                    )
                    == 1
                )
            fill(parent["legs"][1], b["target"])
            parent["legs"][0]["status"] = "canceled"
            assert await m.cycle() and calls == ["POST"]
    finally:
        await control.dispose()
        await executor.dispose()
        async with engine.begin() as cx:
            for r in ("control", "executor", "reader"):
                await cx.execute(text("drop owned by alt_paper_" + r))
                await cx.execute(text("drop role alt_paper_" + r))
