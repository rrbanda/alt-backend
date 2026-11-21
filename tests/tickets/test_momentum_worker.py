import asyncio
from datetime import datetime, timedelta
from decimal import Decimal as D
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app import momentum_worker as worker
from app.config import settings
from app.models.momentum_worker import MomentumRunPosition
from app.research.alt_mom import ET, exit_window, schedule


@pytest.mark.parametrize(
    "path", ["resize", "race_flat", "timeout", "revoked", "cutoff", "expired_resize", "per_fill"]
)
async def test_multisession_worker_restarts_and_reconciles_before_reattaching(
    engine, monkeypatch, path
):
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "INSTALLATION_ID", "momentum-worker")
    scope = settings.gate_scope
    entry = datetime(2026, 11, 23, 9, 45, tzinfo=ET)
    last = sorted(schedule(entry.date(), entry.date()))[14]
    close = schedule(last, last)[last]
    due, cutoff = exit_window(last)
    now = entry + timedelta(seconds=1)
    asset = str(uuid4())
    native = str(uuid4())
    p = dict(
        id="plan",
        scope=scope,
        asset=asset,
        symbol="EX",
        account=native,
        desk="a",
        units=8,
        limit="100",
        stop="95",
        target="110",
        entryAt=entry.isoformat(),
        entryDeadline=(entry + timedelta(seconds=8)).isoformat(),
        cancelAt=entry.replace(hour=10, minute=0).isoformat(),
        session15=str(last),
        approvedFrom=entry.isoformat(),
        expires=close.isoformat(),
        groupMode="PER_FILL" if path == "per_fill" else "AGGREGATE",
        resizeSeconds=10,
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions.begin() as db:
        await db.execute(
            text(
                "insert into accounts(id,scope,type,name,sync_status) values('a',:s,'TAXABLE','offline','SYNCED')"
            ),
            dict(s=scope),
        )
        await db.execute(
            text(
                "insert into trading_gates(environment,installation_id,gate_status) values('test','momentum-worker','OPEN')"
            )
        )
        db.add(
            MomentumRunPosition(
                id="plan",
                scope=scope,
                account_id="a",
                terms=dict(plan=p, permit={}),
                state="AUTHORIZED",
            )
        )
    rows = {}
    fills = []
    writes = []
    revoked = False

    def execution(row, n):
        done = int(row["filled_qty"]) + n
        row.update(
            status="filled" if done == int(row["qty"]) else "partially_filled", filled_qty=str(done)
        )
        fills.append(
            dict(
                id=str(uuid4()),
                order_id=row["id"],
                activity_type="FILL",
                side=row["side"],
                symbol="EX",
                qty=str(n),
                price="100",
                transaction_time=now.isoformat(),
            )
        )

    class Transport:
        async def sample(self, plan, claims, at):
            import copy

            rs = [r for r in rows.values()] + [l for r in rows.values() for l in r.get("legs", [])]
            return dict(
                owned=sum(int(f["qty"]) * (1 if f["side"] == "buy" else -1) for f in fills),
                workingIds=[r["id"] for r in rs if r["status"] in {"partially_filled", "new"}],
                orders=copy.deepcopy(rows),
                activities=list(fills) + list(fills),
                sessionClose=schedule(at.date(), at.date())[at.date()],
                clockAt=at,
                isOpen=True,
                earningsDue=False,
                bid=D("99.99"),
                ask=D(100),
                quoteUntil=entry + timedelta(seconds=8),
            )

        async def send(self, plan, cmd, prewrite):
            await prewrite()
            async with sessions() as db:
                assert (
                    await db.scalar(
                        text("select count(*) from momentum_writes where id=:id"), {"id": cmd["id"]}
                    )
                    == 1
                )
            kind = cmd["kind"]
            writes.append((kind, cmd.get("qty")))
            common = dict(
                id=str(uuid4()),
                client_order_id=cmd["id"],
                asset_id=asset,
                symbol="EX",
                extended_hours=False,
                filled_qty="0",
                status="new",
                qty=str(cmd.get("qty", 0)),
            )
            if kind == "ENTRY":
                rows[cmd["id"]] = common | dict(
                    type="limit",
                    side="buy",
                    time_in_force="day",
                    limit_price="100",
                    order_class="simple",
                )
            elif kind == "OCO":
                rows[cmd["id"]] = common | dict(
                    type="limit",
                    side="sell",
                    time_in_force="gtc",
                    order_class="oco",
                    limit_price="110",
                    legs=[
                        common
                        | dict(
                            id=str(uuid4()),
                            side="sell",
                            type="stop",
                            stop_price="95",
                            time_in_force="gtc",
                        )
                    ],
                )
            elif kind == "CLOSE":
                r = rows[cmd["id"]] = common | dict(type="market", side="sell", time_in_force="day")
                execution(r, cmd["qty"])
            else:
                r = next(v for v in rows.values() if v["id"] == cmd["key"])
                if kind == "CANCEL_GROUP":
                    if path == "timeout":
                        raise httpx.ReadTimeout("broker state unresolved")
                    if len([a for a, _ in writes if a == "CANCEL_GROUP"]) == 1:
                        execution(r, 2 if path == "race_flat" else 1)
                    for l in r["legs"]:
                        l["status"] = "canceled"
                r["status"] = "canceled" if r["status"] != "filled" else "filled"
            # Accepted by mock broker; no ACK is delivered.
            raise httpx.ReadTimeout("lost ACK")

    tr = Transport()

    async def authority(db, row):
        return not revoked

    async def cycle():
        await worker.cycle(
            "plan",
            sessions=async_sessionmaker(engine, expire_on_commit=False),
            transport=tr,
            verify=authority,
            clock=lambda: now,
        )

    await asyncio.gather(cycle(), cycle())
    assert writes == [("ENTRY", 8)]
    parent = next(iter(rows.values()))
    execution(parent, 2)
    await cycle()
    await cycle()
    assert writes[-1] == ("OCO", 2)
    execution(parent, 3)
    now = entry.replace(hour=10, minute=0)
    await cycle()
    await cycle()
    if path == "per_fill":
        assert writes[-1] == ("OCO", 3)
        return
    assert writes[-2:] == [("CANCEL_PARENT", None), ("CANCEL_GROUP", None)]
    if path == "revoked":
        revoked = True
    if path == "expired_resize":
        now += timedelta(seconds=11)
    await cycle()
    await cycle()
    if path in {"timeout", "revoked", "expired_resize"}:
        assert len(writes) == 4
        return
    left = 3 if path == "race_flat" else 4
    assert writes[-1] == ("OCO", left)
    now = cutoff if path == "cutoff" else due
    await cycle()
    await cycle()
    await cycle()
    async with sessions() as db:
        state = (await db.get(MomentumRunPosition, "plan")).state
    if path == "cutoff":
        assert state == "EXIT_PENDING" and len(writes) == 5
    else:
        assert writes[-2:] == [("CANCEL_GROUP", None), ("CLOSE", left)] and state == "CLOSED"
