"""Only called inside forward_clone_activate's guarded, disconnected PG restore."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import async_session_factory as control
from app.research.alt_mom import ET, schedule
from app.research.decisions import digest
from app.services import pilot_pending
from app.services import spy_target_reprice as rp


async def simulate(w):
    async with control.begin() as db:
        p = await pilot_pending.review(
            db, w["desk"], datetime.now(UTC), "infinity", local=True, forward=True
        )
        # Fixture prices stay entirely inside the network-none clone.
        price = (
            Decimal(w["brokerOrders"][1]["limit_price"])
            if w["brokerOrders"][1]["type"] == "limit"
            else Decimal(w["brokerOrders"][2]["limit_price"])
        )
        bid = price - Decimal(".10")
        a = await rp.review(db, p, str(bid - Decimal(".10")))
        packet = dict(recurring=p, exceptionalExit=a)
        await rp.accept_pair(db, packet, digest(packet), datetime.now(UTC), 501)
    at = datetime.fromisoformat(a["validFrom"]) + timedelta(seconds=5)
    clk = dict(
        is_open=True,
        timestamp=at.isoformat(),
        next_close=schedule(at.date(), at.date())[at.astimezone(ET).date()].isoformat(),
    )
    q = dict(
        bp=str(bid),
        ap=str(bid + Decimal(".01")),
        bs=1,
        c=["R"],
        bx="V",
        ax="V",
        t=at.isoformat(),
        **{"as": 1},
    )
    snapshot = w | dict(start=at.isoformat(), end=at.isoformat())
    engine = create_async_engine("postgresql+asyncpg://alt_paper_executor@127.0.0.1/scenario")
    sessions = async_sessionmaker(engine)
    writes = []

    async def observe(b):
        assert b == a
        return snapshot, q, clk

    async def patch(oid, body):
        async with sessions() as d:
            assert await d.scalar(text("select count(*) from spy_reprice_claims")) == 1
        assert oid == a["target"] and set(body) == {"limit_price", "client_order_id"}
        writes.append(body)
        raise TimeoutError("fixture broker received PATCH, response lost")

    async def tick():
        return await rp.once(
            sessions, digest(a), a["account"], a["image"], observe, patch, lambda: at
        )

    try:
        result = await asyncio.gather(tick(), tick(), return_exceptions=True)
        assert sum(isinstance(x, TimeoutError) for x in result) == 1, result
        assert result.count("LOOKUP_ONLY") == 1 and await tick() == "LOOKUP_ONLY"
        assert len(writes) == 1
        print(
            "fixture: concurrent workers + lost PATCH acknowledgment + restart: 1 committed attempt"
        )
        return a, dict(order=a["target"], **writes[0]), str(uuid4()), at + timedelta(seconds=3)
    finally:
        await engine.dispose()
