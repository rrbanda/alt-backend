"""Disconnected replay stage after one fixture V2 activation on a disposable restore."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import momentum_worker
from app.brokers import momentum_updates
from app.config import settings
from app.database import async_session_factory as sessions
from app.database import engine
from app.models.momentum_worker import MomentumRunPosition as Position
from app.models.momentum_worker import MomentumWrite
from app.models.ranked_opening import RankedOpening
from app.models.strategy import ActivationRun, DeskScan, StrategyActivation
from app.research import alt_mom as m
from app.services import auto_ranked_pilot as pilot
from app.services import standing_sleeve as sleeve
from app.services import standing_swing as swing
from app.services import validation_book
from tests.tickets.fee_fixture import fixture_card


async def run():
    assert settings.DATABASE_URL == "postgresql+asyncpg://alt_paper_executor@127.0.0.1/scenario"
    assert not settings.ALPACA_KEY_ID and not settings.ALPACA_SECRET_KEY
    assert not any(
        l.split()[1] == "00000000" for l in Path("/proc/net/route").read_text().splitlines()[1:]
    )
    owner = create_async_engine("postgresql+asyncpg://observer@127.0.0.1/scenario")
    admin = async_sessionmaker(owner)
    async with sessions() as db:
        assert await db.scalar(text("select current_database()")) == "scenario"
        w = (await db.scalar(text("select body from pilot_incident_proofs limit 1")))["witness"]
        flat = await db.scalar(
            text("""select body from spy_smoke_events where
            body->>'state'='FLAT' order by at desc limit 1""")
        )
        d, n, s = w["desk"], w["native"], settings.gate_scope
        base = await sleeve.baseline(db, d, n)
        legacy = base.get("legacyCommissioning")
        if legacy:
            assert flat is None
            flat = w["observation"]
        assert (
            base["riskEpoch"]
            == ("PILOT_RISK_EPOCH_PROTECTED_LEGACY_V1" if legacy else "PILOT_RISK_EPOCH_V2")
            and base["historyStatus"] == "INCOMPLETE_UNKNOWN"
        )
        assert (
            await db.scalar(
                text("""select count(*) from momentum_risk_reads where scope=:s"""),
                {"s": s + ":standing-minutes"},
            )
            == 379
        )
    orders = [dict(x, extended_hours=False) for x in w["brokerOrders"]]
    parent = orders[0]
    kids = orders[1:]
    for leg in kids:
        leg.pop("parent_order_id", None)
        leg.update(
            status="filled" if leg["type"] == "limit" else "canceled",
            filled_qty="1" if leg["type"] == "limit" else "0",
        )
    tp = next(x for x in kids if x["type"] == "limit")
    if legacy:
        for leg in kids:
            leg.update(status="new" if leg is tp else "held", filled_qty="0")
    ranked_parent = None
    original = None
    if link := flat.get("targetReprice"):
        original = tp | dict(
            id=link["old"], status="replaced", replaced_by=link["new"], filled_qty="0"
        )
        tp.update(
            id=link["new"],
            replaces=link["old"],
            client_order_id=link["client"],
            limit_price=link["limit"],
        )
    parent.update(legs=kids, order_class="bracket")
    buy = w["fills"][0] | dict(symbol="SPY", activity_type="FILL")
    sell = buy | dict(
        id="isolated-mock-exit",
        side="sell",
        order_id=tp["id"],
        price=tp["limit_price"],
        transaction_time=flat.get("fixtureExecutionTime", "2026-11-24T20:59:59+00:00"),
    )

    class Broker:
        async def __call__(self, path):
            assert path == "/account"
            return dict(id=n, account_number=settings.ALPACA_EXPECTED_ACCOUNT_NUMBER)

        async def parent(self, cid):
            if cid == w["hold"]["client"]:
                return None
            assert cid == w["client"]
            return parent

        async def order(self, ident):
            if ranked_parent:
                for k in ranked_parent["legs"]:
                    if k["id"] == ident:
                        return k
            if original and original["id"] == ident:
                return original
            return next(x for x in kids if x["id"] == ident)

        async def ranked_parent(self, cid):
            if ranked_parent:
                assert cid == ranked_parent["client_order_id"]
            return ranked_parent

        async def close(self):
            pass

    pilot.ReceiptReader = Broker
    ext = base["externalAssets"][0]

    def snapshot(t):
        snap = dict(
            native=n,
            start=t,
            at=t,
            reconciled=True,
            availableCash=flat["bookedCash"],
            bookedCash=flat["bookedCash"],
            buyingPower=flat["bookedCash"],
            accountEquity="98772",
            externalAssets=[ext],
            positions=[
                dict(asset_id=ext, symbol="AMZN", side="long", qty="74", market_value="18672")
            ],
            orders=[],
            holdings=[],
            openOrderIds=[],
            activities=[
                buy,
                sell,
                dict(
                    id="fixture-spy-cost",
                    order_id=tp["id"],
                    activity_type="FEE",
                    currency="USD",
                    status="executed",
                    date="2026-11-24",
                    net_amount="-0.02",
                ),
            ],
        )

        if legacy:
            snap.update(activities=[buy], orders=[tp], openOrderIds=[tp["id"]])
            snap["positions"].append(
                dict(
                    asset_id=parent["asset_id"],
                    symbol="SPY",
                    side="long",
                    qty="1",
                    market_value="718.78",
                    current_price="718.78",
                )
            )
            snap["externalAssets"].append(parent["asset_id"])
        return snap

    async def account(native):
        assert native == n
        return snapshot(now)

    validation_book.account_sample = account

    async def terms(native, rows, at, **kwargs):
        return {
            r["instrumentId"]: dict(
                **fixture_card(),
                sector=swing.free_paper.BUCKET,
                feePolicy=swing.free_paper.VERSION,
                sectorRef="fixture:sector",
                feeRef="fixture:fee",
                tickUsd=".01",
                validUntil=(at + timedelta(seconds=30)).isoformat(),
            )
            for r in rows
        }

    swing.fetch_terms = terms

    async def quotes(body):
        return [
            m.OpeningQuote(
                assetId=r["asset"],
                asOf=now,
                receivedAt=now,
                validUntil=now + timedelta(seconds=8),
                bid=D(r["limit"]) - D(".01"),
                ask=r["limit"],
                tick=r["tick"],
                feeBound=r["fee"],
                sector=r["sector"],
                sourceRef="fixture",
            )
            for r in body["ranked"]
            if r["maxQty"]
        ]

    real_archive = swing.ranked.archive
    for day, trading_day, valid in [
        (date(2026, 11, 24), date(2026, 11, 25), False),
        (date(2026, 11, 25), date(2026, 11, 27), True),
    ]:
        now = (
            datetime.combine(trading_day, datetime.min.time(), m.ET)
            .replace(hour=9, minute=45)
            .astimezone(UTC)
        )
        if valid:
            batch = real_archive(date(2026, 11, 24), complete=False)
            cal = m.schedule(day - timedelta(days=390), day)
            dates = [k for k in cal if k <= day][-252:]

            def series(strong):
                prices = [
                    D(60) + j * D(".2" if strong else ".01") + (3 if strong and j == 251 else 0)
                    for j in range(252)
                ]
                return tuple(
                    m.Bar(
                        session=k,
                        knownAt=cal[k],
                        open=p,
                        high=p + 1,
                        low=p - 1,
                        close=p,
                        volume=1500000 if j == 251 else 1000000,
                    )
                    for j, (k, p) in enumerate(zip(dates, prices))
                )

            security = batch.securities[0].model_copy(
                update=dict(
                    assetId="fixture-common",
                    ticker="FIX",
                    earningsCoverageThrough=day + timedelta(days=30),
                    scheduledEarnings=(),
                    bars=series(True),
                )
            )
            batch = batch.model_copy(
                update=dict(
                    session=day,
                    warmupStart=dates[0],
                    decisionAt=cal[day],
                    spy=series(False),
                    securities=(security,),
                )
            )
            scan = m.scan(batch)
            assert len(scan["ranked"]) == 1, scan["evaluated"]
            async with admin.begin() as db:
                a = (
                    await db.scalars(
                        select(StrategyActivation).where(
                            StrategyActivation.account_id == d,
                            StrategyActivation.scope == s,
                            StrategyActivation.active.is_(True),
                        )
                    )
                ).one()
                r = scan["ranked"][0]
                db.add(
                    DeskScan(
                        id="fixture-later-scan",
                        scope=s,
                        mode="PAPER",
                        session=day,
                        created=batch.decisionAt,
                        result=dict(
                            strategyVersion=a.version, status="COMPLETE", coverage="COMPLETE"
                        ),
                        selections=[
                            dict(
                                signalId=r["signalId"],
                                instrumentId=r["assetId"],
                                symbol=r["ticker"],
                            )
                        ],
                        evidence={r["signalId"]: dict(snapshotId=scan["sourceDigest"])},
                    )
                )
                await db.flush()
                db.add(
                    ActivationRun(
                        id="fixture-later-run",
                        activation_id=a.id,
                        scan_id="fixture-later-scan",
                        session=day,
                        revision=a.revision,
                        version=a.version,
                        result={},
                        observed=batch.decisionAt,
                    )
                )
            swing.ranked.archive = lambda day, **kwargs: batch
        candidates = sleeve.expected(datetime.fromisoformat(base["at"]), now)
        async with sessions.begin() as db:
            # Market-minute fixture input. Existing raw rows retain their original timestamps/IDs.
            for t in sorted(candidates):
                if t < datetime.fromisoformat(base["at"]):
                    assert "openingObservation" in base
                    continue
                await db.execute(
                    insert(sleeve.Raw)
                    .values(
                        id=sleeve.raw_id(s, d, n, base, t),
                        scope=s + sleeve.minute_series(base),
                        account_id=d,
                        body=sleeve.raw_sample(snapshot(t), base, t),
                    )
                    .on_conflict_do_nothing()
                )
            snap = await pilot.corroborate(
                sessions, s, d, n, snapshot(now), lambda: now, hold=w["hold"], legacy=legacy
            )
            await sleeve.publish(db, d, n, snap, now)
        result = await swing.opening(
            d, n, sessions=sessions, clock=lambda: now, sample=account, quotes=quotes
        )
        async with sessions() as db:
            op = (await db.scalars(select(RankedOpening).where(RankedOpening.id == result))).one()
            assert op.result["pilotFunnel"]["allocated"] == int(valid), op.result
            print("epoch opening:", trading_day, op.result["pilotFunnel"], flush=True)
    async with sessions() as db:
        pos = (await db.scalars(select(Position))).one()
        p = pos.terms["plan"]
        ident = pos.id
    assert p["units"] == 1 and p["symbol"] == "FIX"
    if legacy:
        # Counterfactual branch at final handoff: the original target fills
        # between allocation and the fresh submission check. No send transport.
        from copy import deepcopy

        saved = deepcopy(kids)
        tp.update(status="filled", filled_qty="1")
        next(k for k in kids if k["type"] == "stop").update(status="canceled")
        changed = snapshot(now)
        changed.update(orders=[], openOrderIds=[], positions=changed["positions"][:1])
        changed["activities"].append(sell | dict(transaction_time=now.isoformat()))
        changed["bookedCash"] = str(D(changed["bookedCash"]) + D(sell["price"]))
        changed = await pilot.corroborate(
            sessions, s, d, n, changed, lambda: now, hold=w["hold"], legacy=legacy, own=ident
        )
        async with sessions() as db:
            try:
                await swing.permitted(db, pos, "ENTRY", now, snap=changed)
            except ValueError as e:
                assert str(e) == "COMBINED_RISK_OR_LEGACY_STATE_CHANGED", e
            else:
                raise AssertionError("commissioning exit race did not block")
            assert not await db.scalar(select(MomentumWrite.id))
        for k, prior_leg in zip(kids, saved, strict=True):
            k.update(prior_leg)
        print("clone: SPY fill race blocked prewrite; zero entry claims")
    momentum_updates.updates.changed(True, n)
    sent = []
    book = dict(owned=0, orders={}, workingIds=[], activities=[])

    async def sample(plan, claims, at):
        return book | dict(
            isOpen=True,
            clockAt=at,
            sessionClose=m.schedule(trading_day, trading_day)[trading_day],
            bid=D(p["limit"]) - D(".01"),
            ask=D(p["limit"]),
            earningsDue=False,
            quoteUntil=at + timedelta(seconds=8),
        )

    async def send(plan, cmd, prewrite):
        await prewrite()
        assert not sent and cmd["kind"] == "ENTRY"
        async with sessions() as db:
            assert (await db.get(MomentumWrite, cmd["id"])).position_id == ident
        sent.append(cmd["id"])

    async def cycle():
        await momentum_worker.cycle(
            ident,
            sessions=async_sessionmaker(engine, expire_on_commit=False),
            clock=lambda: now,
            transport=SimpleNamespace(sample=sample, send=send),
        )
        async with sessions() as db:
            row = await db.get(Position, ident)
            print("execution:", row.state, len(sent), flush=True)
            return row.state, row.observation

    await cycle()
    assert len(sent) == 1
    com = dict(
        asset_id=p["asset"],
        symbol="FIX",
        time_in_force="gtc",
        extended_hours=False,
        qty="1",
        filled_qty="0",
        side="sell",
    )
    t = com | dict(id=str(uuid4()), type="limit", limit_price=p["target"], status="new")
    sl = com | dict(id=str(uuid4()), type="stop", stop_price=p["stop"], status="held")
    par = com | dict(
        id=str(uuid4()),
        client_order_id=sent[0],
        order_class="bracket",
        type="limit",
        limit_price=p["limit"],
        side="buy",
        status="filled",
        filled_qty="1",
        legs=[t, sl],
    )
    now += timedelta(seconds=2)
    fill = dict(
        id="mock-buy",
        order_id=par["id"],
        symbol="FIX",
        activity_type="FILL",
        side="buy",
        price=p["limit"],
        qty="1",
        transaction_time=now.isoformat(),
    )
    book.update(
        owned=1,
        orders={sent[0]: par},
        workingIds=[t["id"]],
        activities=[fill],
        directChildren={x["id"]: x.copy() for x in [t, sl]},
        openRows=[t.copy()],
    )
    state, _ = await cycle()
    assert state == "PROTECTED"
    if legacy:
        from app.services.protected_commissioning import monitor_cash
        from app.services.spy_smoke import observation

        ranked_parent = par
        both = snapshot(now)
        both["orders"].append(t)
        both["openOrderIds"].append(t["id"])
        both["positions"].append(
            dict(
                asset_id=p["asset"],
                symbol="FIX",
                side="long",
                qty="1",
                market_value=p["limit"],
                current_price=p["limit"],
            )
        )
        both["activities"].append(fill)
        both["bookedCash"] = str(D(both["bookedCash"]) - D(p["limit"]))
        terms = dict(
            asset=parent["asset_id"],
            limit=parent["limit_price"],
            target=tp["limit_price"],
            stop=legacy["stopPrice"],
            cash=str(D(w["observation"]["bookedCash"]) + D(buy["price"])),
            quoteAt=buy["transaction_time"],
        )

        async def monitor(snap):
            obs = observation(terms, w["client"], parent, snap, kids)
            async with sessions() as db:
                return await monitor_cash(db, s, d, n, snap, Broker(), obs, lambda: now)

        assert (await monitor(both))["cashBasis"] == "ACCOUNT_WIDE_VERIFIED_OWNERSHIP_PARTITION"
        tp.update(status="filled", filled_qty="1")
        next(k for k in kids if k["type"] == "stop").update(status="canceled")
        both.update(
            orders=[t],
            openOrderIds=[t["id"]],
            positions=[r for r in both["positions"] if r["symbol"] != "SPY"],
        )
        sell["transaction_time"] = now.isoformat()
        both["activities"].append(sell)
        both["bookedCash"] = str(D(both["bookedCash"]) + D(sell["price"]))
        confirmed = await monitor(both)
        assert (
            confirmed["state"] == "FLAT"
            and confirmed["cashTied"]
            and not confirmed["legacyOnlyCashComparison"]
        )
        print("clone: SPY exited and cash reconciled while FIX remained protected")
    # Exercise the installed control path in a separate process/DB login.
    # Recovery remains attached to the prior position and never starts an entry.
    import os
    import subprocess
    import sys

    for action in ("pause-entries", "stop-paper"):
        ctl = os.environ | dict(
            DATABASE_URL="postgresql+asyncpg://alt_paper_control@127.0.0.1/scenario",
            BOT_MODE="DISABLED",
            MOMENTUM_VALIDATION_WORKER="False",
        )
        subprocess.run(
            [sys.executable, "-Bm", "scripts.paper_admin", action, "--uid", "501", "--desk", d],
            env=ctl,
            check=True,
            stdout=subprocess.DEVNULL,
        )
        async with sessions() as db:
            from app.services import standing_grant

            assert (
                await standing_grant.active(
                    db, s, d, n, now, grant_id=p["standingGrant"], for_entry=False
                )
            )["id"] == p["standingGrant"]
            try:
                await standing_grant.active(db, s, d, n, now, grant_id=p["standingGrant"])
            except ValueError:
                pass
            else:
                raise AssertionError("revoked entry permission")
    now += timedelta(minutes=5)
    t.update(status="filled", filled_qty="1")
    sl.update(status="canceled")
    book.update(
        owned=0,
        workingIds=[],
        activities=[
            fill,
            fill
            | dict(
                id="mock-sell",
                order_id=t["id"],
                price=p["target"],
                side="sell",
                transaction_time=now.isoformat(),
            ),
        ],
        directChildren={x["id"]: x.copy() for x in [t, sl]},
        openRows=[],
    )
    state, obs = await cycle()
    assert state == "CLOSED"
    state, obs = await cycle()
    assert state == "CLOSED" and obs["realizedNetUsd"] is None
    from app.services.pilot_cost_ledger import current

    gross = D(p["target"]) - D(p["limit"])
    snap = snapshot(now)
    if legacy:
        snap["positions"] = snap["positions"][:1]
        snap.update(orders=[], openOrderIds=[])
        snap["activities"].append(sell)
        snap["bookedCash"] = str(D(snap["bookedCash"]) + D(sell["price"]))

        async def current(db, s, d, n, snap, base):
            from app.services.protected_commissioning import account_partition, persist

            parts = await account_partition(db, legacy, w["hold"], snap, Broker(), lambda: now)
            await persist(db, parts["v2Ledger"])
            return parts["v2Ledger"]

    snap["activities"] += book["activities"]
    snap["bookedCash"] = str(D(snap["bookedCash"]) + gross)
    async with sessions.begin() as db:
        initial = await current(db, s, d, n, snap, base)
    snap["activities"].append(
        dict(
            id="fixture-late-charge",
            activity_type="FEE",
            status="executed",
            currency="USD",
            net_amount="-0.01",
            order_id=t["id"],
            date=str(trading_day),
        )
    )
    snap["bookedCash"] = str(D(snap["bookedCash"]) - D(".01"))
    async with sessions.begin() as db:
        adjusted = await current(db, s, d, n, snap, base)
    async with sessions.begin() as db:
        assert adjusted == await current(db, s, d, n, snap, base)
    a = initial["trades"][ident]
    c = adjusted["trades"][ident]
    assert a["finalNetUsd"] is None and c["finalNetUsd"] is None
    assert D(c["provisionalNetUsd"]) == gross - D(".01") - D(p["feeBoundUsd"])
    assert D(c["provisionalNetUsd"]) == D(a["provisionalNetUsd"]) - D(".01")
    print("fixture accounting:", c, "claims:", len(sent))
    await owner.dispose()


if __name__ == "__main__":
    asyncio.run(run())
