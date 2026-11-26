"""Run inside the network-none disposable namespace, never on an operational database."""

import asyncio
import json
import os
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.database import async_session_factory as control
from app.research.decisions import digest
from app.services import auto_ranked_pilot as pilot
from app.services import pilot_pending as pending
from scripts.pilot_eligibility import step


async def run():
    coexist = os.getenv("COEXIST_SCENARIO") == "1"
    assert settings.DATABASE_URL == "postgresql+asyncpg://alt_paper_control@127.0.0.1/scenario"
    assert not settings.ALPACA_SECRET_KEY and not settings.ALPACA_KEY_ID
    assert "00000000" not in [
        x.split()[1] for x in Path("/proc/net/route").read_text().splitlines()[1:]
    ]
    owner = create_async_engine("postgresql+asyncpg://observer@127.0.0.1/scenario")
    async with async_sessionmaker(owner).begin() as db:
        assert await db.scalar(text("select current_database()")) == "scenario"
        prior_grants = set(await db.scalars(text("select id from standing_grants")))
        w = (await db.scalar(text("select body from pilot_incident_proofs limit 1")))["witness"]
        n = w["native"]
        d = w["desk"]
        assert n == settings.MOMENTUM_VALIDATION_ACCOUNT_ID
        entry = await db.scalar(
            text("select body from spy_smoke_events where ref=:r and event='ENTRY'"),
            {"r": w["ref"]},
        )
        obs = w["observation"]
        orders = [dict(x, extended_hours=False) for x in w["brokerOrders"]]
        parent = orders[0]
        kids = orders[1:]
        price = entry["terms"]["target"]
        selltime = "2026-11-24T20:59:59+00:00"
        target = next(x for x in kids if x["type"] == "limit")
        original = None
        if os.getenv("REPRICE_SCENARIO") == "1":
            from app.services.spy_target_reprice import replacement_read
            from tests.tickets.reprice_clone_race import simulate

            a, cmd, new, exit_at = await simulate(w)
            original = target | dict(replaced_by=new, status="replaced")
            original.pop("parent_order_id", None)
            target.update(
                id=new,
                replaces=original["id"],
                client_order_id=cmd["client_order_id"],
                limit_price=cmd["limit_price"],
            )
            price = cmd["limit_price"]
            selltime = exit_at.isoformat()
        for x in kids:
            if x.get("parent_order_id") is None:
                x.pop("parent_order_id", None)
            x.update(
                status="filled" if x == target else "canceled",
                filled_qty="1" if x == target else "0",
            )
        parent.update(legs=kids, order_class="bracket")
        buy = w["fills"][0] | dict(symbol="SPY", activity_type="FILL")
        sell = buy | dict(
            id="isolated-mock-exit",
            side="sell",
            order_id=target["id"],
            price=price,
            transaction_time=selltime,
        )
        cash = str(Decimal(obs["bookedCash"]) + Decimal(price) - Decimal(".02"))
        flat = obs | dict(
            state="FLAT",
            cashTied=False,
            owned="0",
            bookedCash=cash,
            gross=str(Decimal(price) - Decimal(buy["price"])),
            protectionBasis=None,
            legs=[[x["id"], x["type"], x["status"]] for x in kids],
            executions=obs["executions"]
            | {sell["id"]: digest([target["id"], "1", price, selltime])},
        )
        if original:
            terms = (
                await db.scalar(
                    text("select body from spy_smoke_approval where ref=:r"), {"r": w["ref"]}
                )
            ) | entry["terms"]
            flat, link = replacement_read(
                a,
                cmd,
                terms,
                parent,
                original,
                kids,
                dict(
                    native=n,
                    reconciled=True,
                    positions=[],
                    orders=[],
                    activities=[buy, sell],
                    bookedCash=cash,
                ),
            )
            flat["targetReprice"] = link | {"consent": digest(a)}
            flat["fixtureExecutionTime"] = selltime
        if not coexist:
            await db.execute(
                text(
                    "insert into spy_smoke_events(ref,event,body) values(:r,:e,cast(:b as jsonb)) on conflict do nothing"
                ),
                dict(r=w["ref"], e="READ:" + digest(flat), b=json.dumps(flat)),
            )

    if coexist:
        for x in kids:
            x.update(status="new" if x is target else "held", filled_qty="0")
        cash = obs["bookedCash"]

    class Broker:
        async def __call__(self, path):
            assert path == "/account"
            return dict(id=n, account_number=settings.ALPACA_EXPECTED_ACCOUNT_NUMBER)

        async def parent(self, cid):
            if cid == w["hold"]["client"]:
                return None
            assert cid == entry["client"]
            return parent

        async def order(self, ident):
            if original and ident == original["id"]:
                return original
            return next(x for x in kids if x["id"] == ident)

        async def close(self):
            pass

    async def book(account):
        assert account == n
        t = exit_at if original else datetime.now(UTC)
        ext = (await getbase())["externalAssets"][0]
        snapshot = dict(
            native=n,
            start=t,
            at=t,
            reconciled=True,
            availableCash=cash,
            bookedCash=cash,
            accountEquity="98772",
            buyingPower=cash,
            holdings=[],
            externalAssets=[ext],
            positions=[
                dict(asset_id=ext, symbol="AMZN", qty="74", side="long", market_value="18672")
            ],
            orders=[],
            openOrderIds=[],
            activities=[
                buy,
                sell,
                dict(
                    id="fixture-spy-cost",
                    order_id=target["id"],
                    activity_type="FEE",
                    currency="USD",
                    status="executed",
                    date="2026-11-24",
                    net_amount="-0.02",
                ),
            ],
        )

        if coexist:
            snapshot.update(activities=[buy], orders=[target], openOrderIds=[target["id"]])
            snapshot["positions"].append(
                dict(
                    asset_id=parent["asset_id"],
                    symbol="SPY",
                    side="long",
                    qty="1",
                    current_price="718.78",
                    market_value="718.78",
                )
            )
            snapshot["externalAssets"].append(parent["asset_id"])
        return snapshot

    pilot.ReceiptReader = Broker
    from app.brokers import mechanical_reader

    mechanical_reader.ReceiptReader = Broker
    pending.account_sample = book
    if original:
        activate = pending.activate

        async def fixture_activate(ref):
            return await activate(ref, clock=lambda: exit_at)

        pending.activate = fixture_activate
    from app.services import validation_book

    validation_book.account_sample = book

    async def getbase():
        async with control() as db:
            return await db.scalar(text("select baseline from standing_sleeves"))

    async with control.begin() as db:
        from app.services import pilot_incidents as incidents

        incidents.ReceiptReader = Broker
        incidents.account_sample = book
        occ = (
            await db.execute(
                text("""select e.event,e.at from spy_smoke_events e
             left join pilot_incident_proofs p using(ref,event) where e.event like '%:occ:%'
             and p.ref is null""")
            )
        ).all()
        for ev, t in occ:
            print("clone: verifying", ev.split(":")[0])
            await incidents.record(db, settings.gate_scope, d, n, w["ref"], ev, t)
        ref = await db.scalar(
            text("""select ref from pilot_pending_consents where body ? 'riskEpochTerms'
                and body->>'releaseImage'=:image"""),
            {"image": settings.PAPER_EXECUTOR_IMAGE},
        )
        if not ref:
            p = await pending.review(
                db, d, datetime.now(UTC), "infinity", local=True, forward=True, coexist=coexist
            )
            ref = await pending.accept(db, p, datetime.now(UTC), host_uid=501)
    for expected in ["ACTIVATED", "ALREADY_CONSUMED"]:
        result = await step(d)
        print("clone:", result["state"], result.get("reason", ""))
        assert result["state"] == expected
    async with control() as db:
        # A restored desk retains disabled historical grants. Prove the exact
        # added row and single active authority without deleting that history.
        grants = set(await db.scalars(text("select id from standing_grants")))
        assert grants == prior_grants | {ref} and ref not in prior_grants
        assert list(await db.scalars(text("""select id from standing_grants
            where policy ? 'pilotPolicy' and disabled_at is null"""))) == [ref]
    await owner.dispose()


asyncio.run(run())
