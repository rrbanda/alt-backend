"""Offline acceptance on a network-none restore AFTER #34 activation. No provider credentials."""

import asyncio
import json
import os
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import momentum_worker as worker
from app.brokers import alpaca_paper, mechanical_reader, momentum_updates
from app.config import settings
from app.database import async_session_factory as executor
from app.models.momentum_worker import MomentumRunPosition as Position
from app.models.momentum_worker import MomentumWrite
from app.services import auto_ranked_pilot as pilot
from app.services import free_paper, ranked_opening, validation_book
from app.services import one_shot_validation as once
from app.services import standing_sleeve as sleeve
from tests.tickets.adapter_clone_transport import fixture_transport


async def main():
    assert settings.DATABASE_URL == "postgresql+asyncpg://alt_paper_executor@127.0.0.1/scenario"
    assert not settings.ALPACA_KEY_ID and not settings.ALPACA_SECRET_KEY
    assert not any(
        l.split()[1] == "00000000" for l in Path("/proc/net/route").read_text().splitlines()[1:]
    )
    raw = json.loads(Path("/evidence/reads.json").read_bytes())
    ctl_engine = create_async_engine("postgresql+asyncpg://alt_paper_control@127.0.0.1/scenario")
    ctl = async_sessionmaker(ctl_engine)
    scope, n = settings.gate_scope, settings.MOMENTUM_VALIDATION_ACCOUNT_ID
    settings.ALPACA_EXPECTED_ACCOUNT_NUMBER = raw["account_number"]
    async with ctl() as db:
        d = await db.scalar(text("select desk from pilot_risk_epochs"))
        base = await db.scalar(text("select baseline from pilot_risk_epochs"))
        hold = await pilot.original_hold(db, scope, d, n)
    assert raw["snap"]["native"] == n
    now = datetime(2026, 11, 27, 15, 1, 0, tzinfo=UTC)
    stamp = lambda: now
    ranked = None

    class Reader:
        async def __call__(self, path):
            if path == "/account":
                return dict(id=n, account_number=raw["account_number"])
            assert path == "/clock"
            return dict(timestamp=now.isoformat(), next_close="2026-11-27T18:00:00Z", is_open=True)

        async def parent(self, cid):
            if cid == hold["client"]:
                return None
            assert cid == base["legacyCommissioning"]["client"]
            return raw["parent"]

        async def ranked_parent(self, cid):
            if ranked:
                assert ranked["client_order_id"] == cid
            return ranked

        async def order(self, oid):
            return next(
                x for x in raw["kids"] + (ranked["legs"] if ranked else []) if x["id"] == oid
            )

        async def day_fills(self, day):
            assert day == "2026-11-24"
            return raw["page"]

        async def close(self):
            pass

    pilot.ReceiptReader = Reader
    mechanical_reader.ReceiptReader = Reader

    def snapshot(t):
        return json.loads(json.dumps(raw["snap"])) | dict(start=t, at=t)

    async def account(native):
        assert native == n
        return snapshot(now)

    validation_book.account_sample = account
    archive = ranked_opening.archive(date(2026, 11, 24))
    asset = free_paper.directory(archive)["GILD"]
    # The dated instrument directory and the fee/clock/quote fixtures are read
    # only in this disconnected process. They never enter the operational archive.
    ranked_opening.archive = lambda *a, **kw: archive

    async def read(path, params=None, **kwargs):
        if path == "/account":
            return dict(
                id=n,
                account_number=raw["account_number"],
                status="ACTIVE",
                account_blocked=False,
                trading_blocked=False,
                trade_suspended_by_user=False,
            )
        if path.startswith("/assets/"):
            return dict(
                id=asset,
                symbol="GILD",
                name="GILD common stock",
                tradable=True,
                status="active",
                exchange="NASDAQ",
                **{"class": "us_equity"},
            )
        assert path == "/stocks/GILD/quotes/latest"
        return dict(
            symbol="GILD",
            quote=dict(
                ap="120", bp="119.99", t=now.isoformat(), bs=2, c=["R"], ax="V", bx="V", **{"as": 2}
            ),
        )

    async def public_source(at):
        return at, "fixture-grid"

    alpaca_paper.read = read
    free_paper.public.sources = public_source
    async with executor.begin() as db:
        last = await db.scalar(
            text("""select max((body->>'at')::timestamptz) from momentum_risk_reads
            where scope=:s"""),
            dict(s=scope + sleeve.minute_series(base)),
        )
        for t in sorted(sleeve.expected(datetime.fromisoformat(base["at"]), now)):
            if t <= last:
                continue
            await db.execute(
                insert(sleeve.Raw)
                .values(
                    id=sleeve.raw_id(scope, d, n, base, t),
                    scope=scope + sleeve.minute_series(base),
                    account_id=d,
                    body=sleeve.raw_sample(snapshot(t), base, t),
                )
                .on_conflict_do_nothing()
            )
    async with ctl.begin() as db:
        review = await once.review(db, d, ceiling="130", clock=stamp)
        a, ref = review["terms"], review["ref"]
        assert not await db.scalar(text("select count(*) from validation_once_consents"))
        for _ in range(2):
            assert await once.accept(db, d, a, ref, 501, now) == ref
    settings.BOT_MODE = "PAPER"
    settings.MOMENTUM_VALIDATION_WORKER = True
    settings.PAPER_RANKED_PILOT_WORKER = True
    results = await asyncio.gather(*(once.seed(d, n, executor, stamp) for _ in range(2)))
    assert results.count(ref) == 1
    async with executor() as db:
        p = (await db.get(Position, ref)).terms["plan"]
    state = dict(owned=0, orders={}, workingIds=[], activities=[])
    sent = []
    momentum_updates.updates.changed(True, n)
    wire = fixture_transport(p, stamp, lambda: state, snapshot, sent, executor)

    async def cycle():
        await worker.cycle(ref, sessions=executor, transport=wire, clock=stamp)
        async with executor() as db:
            return (await db.get(Position, ref)).state

    assert await cycle() == "RECONCILE" and len(sent) == 1
    import subprocess

    subprocess.run(
        [sys.executable, "-Bm", "tests.tickets.restart_validation_probe"],
        check=True,
        env=os.environ
        | dict(
            FIXTURE_AT=now.isoformat(),
            PAPER_INCIDENT_DIR=settings.PAPER_INCIDENT_DIR,
            BOT_MODE="PAPER",
            MOMENTUM_VALIDATION_WORKER="True",
            PAPER_RANKED_PILOT_WORKER="True",
        ),
    )
    from app.services.momentum_incident import flush
    from scripts.pilot_eligibility import recovery_ref

    await flush(executor)
    async with ctl() as db:
        assert (
            await recovery_ref(db, dict(s=scope, d=d, n=n, image=settings.PAPER_EXECUTOR_IMAGE))
            == ref
        )
        assert (
            await db.scalar(
                text("select generation from paper_validation_epochs where scope=:s"), {"s": scope}
            )
            > a["epoch"]
        )
    print("validated: separate owner receipt; concurrent seed; durable claim; wire ACK lost")
    common = dict(
        asset_id=asset,
        symbol="GILD",
        time_in_force="gtc",
        extended_hours=False,
        side="sell",
        qty="1",
        filled_qty="0",
    )
    tp = common | dict(id=str(uuid4()), type="limit", limit_price=p["target"], status="new")
    sl = common | dict(id=str(uuid4()), type="stop", stop_price=p["stop"], status="held")
    ranked = common | dict(
        id=str(uuid4()),
        type="limit",
        limit_price=p["limit"],
        client_order_id=sent[0],
        order_class="bracket",
        legs=[tp, sl],
        side="buy",
        filled_qty="1",
        status="filled",
    )
    now += timedelta(seconds=2)
    buy = dict(
        id="validation-buy",
        order_id=ranked["id"],
        symbol="GILD",
        activity_type="FILL",
        side="buy",
        qty="1",
        price=p["limit"],
        transaction_time=now.isoformat(),
    )
    state.update(
        owned=1,
        orders={sent[0]: ranked},
        workingIds=[tp["id"]],
        openRows=[tp.copy()],
        activities=[buy],
    )
    assert await cycle() == "PROTECTED" and len(sent) == 1
    now += timedelta(minutes=7)
    tp.update(status="filled", filled_qty="1")
    sl.update(status="canceled")
    sell = buy | dict(
        id="validation-sell",
        order_id=tp["id"],
        side="sell",
        price=p["target"],
        transaction_time=now.isoformat(),
    )
    state.update(owned=0, workingIds=[], openRows=[], activities=[buy, sell])
    assert await cycle() == "CLOSED"
    snap = snapshot(now)
    gross = D(sell["price"]) - D(buy["price"])
    snap["bookedCash"] = str(D(snap["bookedCash"]) + gross - D(".01"))
    snap["activities"] += [
        buy,
        sell,
        dict(
            id="validation-fee",
            activity_type="FEE",
            date="2026-11-27",
            order_id=tp["id"],
            currency="USD",
            status="executed",
            net_amount="-.01",
        ),
    ]
    async with executor.begin() as db:
        from app.services.protected_commissioning import account_partition, persist

        parts = await account_partition(
            db, base["legacyCommissioning"], hold, snap, Reader(), stamp
        )
        ledger = parts["v2Ledger"]
        await persist(db, ledger)
        t = ledger["trades"][ref]
        assert t["resultClass"] == "EXECUTION_VALIDATION_ONLY" and t["finalNetUsd"] is None
        assert D(t["provisionalNetUsd"]) == gross - D(".01") - D(a["feeReserveUsd"])
        assert await db.scalar(text("select count(*) from validation_once_attempts")) == 1
        assert (
            await db.scalar(select(MomentumWrite.id).where(MomentumWrite.position_id == ref))
            == sent[0]
        )
        print(
            "fixture only: protected -> closed; actual adapter 1 mocked POST;",
            {
                k: t[k]
                for k in ("grossUsd", "postedUsd", "reserveUsd", "provisionalNetUsd", "finalNetUsd")
            },
        )
        assert not await recovery_ref(
            db, dict(s=scope, d=d, n=n, image=settings.PAPER_EXECUTOR_IMAGE)
        )
    await ctl_engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
