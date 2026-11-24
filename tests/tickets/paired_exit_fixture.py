"""Controlled broker responses; no network, credentials, or operational grants."""

from copy import deepcopy
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.brokers.alpaca_paper import stamp
from app.research.decisions import digest
from app.services import mechanical_gateway as gateway, mechanical_successor_exit as ex


async def restart_exit(engine, db, monkeypatch, mock, old, proposal, fault):
    import asyncio

    ticket = digest(proposal)
    asset = proposal["order"]["asset"]
    native = proposal["native"]
    now = stamp(proposal["order"]["timeExit"]["from"]) + timedelta(seconds=1)
    await db.execute(
        text(
            f"alter table mechanical_claims_v2 alter column claimed_at set default timestamptz '{now.isoformat()}'"
        )
    )
    await db.commit()
    client = {old: "pv-" + old[:40], ticket: "pv2-" + ticket[:40]}
    parents, activities, written, extra = {}, [], [], {}
    for t in client:
        common = dict(
            symbol="AAPL", asset_id=asset, extended_hours=False, time_in_force="gtc", qty="1"
        )
        leg = common | dict(side="sell", filled_qty="0", status="new")
        legs = [
            leg | dict(id=str(uuid4()), type="limit", limit_price="108"),
            leg | dict(id=str(uuid4()), type="stop", stop_price="96"),
        ]
        parents[t] = common | dict(
            id=str(uuid4()),
            client_order_id=client[t],
            type="limit",
            side="buy",
            order_class="bracket",
            limit_price="100",
            filled_qty="1",
            status="filled",
            legs=legs,
        )
        activities.append(
            dict(
                id=str(uuid4()),
                order_id=parents[t]["id"],
                qty="1",
                price="100",
                side="buy",
                transaction_time=(now - timedelta(minutes=1)).isoformat(),
                symbol="AAPL",
                activity_type="FILL",
            )
        )
    if fault == "original_gap":
        parents[old]["legs"][1]["status"] = "held"
    if fault == "parent_cutoff":
        activities.pop()
        parents[ticket].update(status="new", filled_qty="0")
        for leg in parents[ticket]["legs"]:
            leg["status"] = "held"

    def book():
        orders = [
            r.copy() for parent in parents.values() for r in parent["legs"] if r["status"] == "new"
        ]
        if parents[ticket]["status"] == "new":
            orders.append(parents[ticket].copy())
        shares = sum(1 if f["side"] == "buy" else -1 for f in activities)
        cash = D(40000) + sum(
            D(f["price"]) * (1 if f["side"] == "sell" else -1) for f in activities
        )
        return dict(
            start=now,
            at=now,
            native=native,
            reconciled=True,
            bookedCash=str(cash),
            orders=orders,
            openOrderIds=[r["id"] for r in orders],
            activities=deepcopy(activities),
            positions=[dict(asset_id=asset, symbol="AAPL", side="long", qty=str(shares))]
            if shares
            else [],
        )

    class Reader:
        async def __call__(self, path):
            assert path == "/account"
            return dict(id=native, account_number="fixture")

        async def parent(self, cid):
            return deepcopy(next((parents[k] for k in client if client[k] == cid), extra.get(cid)))

        async def close(self):
            pass

    async def sample(n, **_):
        assert n == native
        return book()

    monkeypatch.setattr(gateway, "account_sample", sample)

    async def market(path, *args, **kw):
        if path == "/clock":
            return dict(timestamp=now.isoformat(), is_open=True)
        if path == "/stocks/AAPL/quotes/latest":
            return dict(
                symbol="AAPL",
                quote=dict(
                    t=now.isoformat(), bp=101, ap=101.01, bs=1, **{"as": 1}, c=["R"], bx="V", ax="V"
                ),
            )
        return next(
            r.copy()
            for r in [parents[ticket], *parents[ticket]["legs"]]
            if path == "/orders/" + r["id"]
        )

    async def send(method, path, **kw):
        written.append((method, path))
        if method == "DELETE":
            if fault == "parent_cutoff":
                assert path == "/" + parents[ticket]["id"]
                parents[ticket]["status"] = "canceled"
                for leg in parents[ticket]["legs"]:
                    leg["status"] = "canceled"
                return
            assert path == "/" + parents[ticket]["legs"][0]["id"]
            for r in parents[ticket]["legs"]:
                r["status"] = "canceled"
            if fault == "cancel_fill_race":
                b_target = parents[ticket]["legs"][0]
                b_target.update(status="filled", filled_qty="1")
                activities.append(
                    activities[1]
                    | dict(
                        id=str(uuid4()),
                        order_id=b_target["id"],
                        side="sell",
                        price="108",
                        transaction_time=now.isoformat(),
                    )
                )
            return
        order = kw["json"]
        assert method == "POST" and path == "" and order["qty"] == "1" and order["side"] == "sell"
        fill = order | dict(
            id=str(uuid4()), filled_qty="1", asset_id=asset, status="filled", order_class="simple"
        )
        extra[order["client_order_id"]] = fill
        activities.append(
            activities[-1]
            | dict(
                id=str(uuid4()),
                order_id=fill["id"],
                price="101",
                side="sell",
                transaction_time=now.isoformat(),
            )
        )
        if fault == "lost_ioc_ack":
            raise TimeoutError("fixture response lost after fill")

    async def fixture_guard(*_):
        pass

    async def restart():
        # New engine and connections: only broker state and committed PostgreSQL
        # records persist. Exercise the same exit step installed in the worker.
        e = create_async_engine(engine.url, poolclass=NullPool)
        try:
            return await ex._tick(
                old,
                ticket,
                e,
                Reader,
                market,
                send,
                lambda: now,
                fixture_guard,
                fixture_guard,
                SimpleNamespace(connected=True, generation=1, native=native),
            )
        finally:
            await e.dispose()

    a = deepcopy(parents[old])
    first = await restart()
    if fault == "parent_cutoff":
        await restart()
        assert written == [("DELETE", "/" + parents[ticket]["id"])]
        assert parents[old] == a and first["receipt"]["lots"][old]["covered"] == "1"
        return
    if fault == "original_gap":
        assert first["latched"] and "ORIGINAL_PROTECTION_UNVERIFIED" in first["receipt"]["blockers"]
        assert (
            not written
            and await db.scalar(
                text(
                    "select count(*) from alerts where severity='CRITICAL' and alert_type='ORIGINAL_PROTECTION_UNVERIFIED'"
                )
            )
            == 1
        )
        return
    assert first["receipt"]["lots"][old]["covered"] == "1"
    if fault == "lost_ioc_ack":
        import pytest

        with pytest.raises(TimeoutError):
            await restart()
    else:
        await asyncio.gather(restart(), restart())
    result = await restart()
    assert written == [("DELETE", "/" + parents[ticket]["legs"][0]["id"])] + (
        [] if fault == "cancel_fill_race" else [("POST", "")]
    )
    assert parents[old] == a and result["receipt"]["lots"][old]["covered"] == "1"
    assert result["receipt"]["lots"][ticket]["terminalFlat"] and result["receipt"]["cashReconciled"]
    target, stop = parents[old]["legs"]
    target.update(status="filled", filled_qty="1")
    stop["status"] = "canceled"
    activities.append(
        activities[0]
        | dict(
            id=str(uuid4()),
            order_id=target["id"],
            price="108",
            side="sell",
            transaction_time=now.isoformat(),
        )
    )
    flat = (await restart())["receipt"]
    assert (
        len(written) == (1 if fault == "cancel_fill_race" else 2)
        and not book()["positions"]
        and not book()["orders"]
    )
    assert all(x["terminalFlat"] for x in flat["lots"].values()) and flat["cashReconciled"]
    assert book()["bookedCash"] == ("40016" if fault == "cancel_fill_race" else "40009")
