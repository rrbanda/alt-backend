"""AR-001/002/003/004. Offline grant consumer, ranked opening and handoff."""

import asyncio
import json
from datetime import datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text

from app import momentum_worker as worker
from app.auth import User
from app.brokers import momentum_updates
from app.config import settings
from app.models.momentum_worker import MomentumRunPosition as Position
from app.models.momentum_worker import MomentumWrite
from app.models.ranked_opening import RankedOpening
from app.models.risk import RiskSnapshot
from app.models.strategy import ActivationRun, DeskScan, StrategyActivation
from app.research import alt_mom as m
from app.research.decisions import digest
from app.services import momentum_pnl, standing_sleeve, validation_exit_recovery
from app.services import standing_grant as grant
from app.services import standing_swing as swing
from tests.research.test_alt_mom import batch
from tests.tickets.fee_fixture import fixture_card
from tests.tickets.standing_fixture import original  # noqa: F401
from tests.tickets.test_one_recovery_oco import sample_case


async def _replay_free_processes(positions, engine, native, now, settings):
    """Simulated exchange, one new interpreter on every dispatch/reconciliation."""
    import os
    import sys
    from uuid import uuid4

    assert engine.url.database.startswith("alt_test_")
    env = {k: os.environ[k] for k in ("PATH", "PYTHONPATH") if k in os.environ}
    env.update(
        DATABASE_URL=engine.url.render_as_string(hide_password=False),
        TRADING_MODE="PAPER",
        BOT_MODE="PAPER",
        ENVIRONMENT="paper",
        MOMENTUM_VALIDATION_WORKER="true",
        MOMENTUM_STANDING_PAPER="true",
        INSTALLATION_ID=settings.INSTALLATION_ID,
        OWNER_SUBJECT=settings.OWNER_SUBJECT,
        MOMENTUM_VALIDATION_ACCOUNT_ID=native,
    )

    async def step(pos, t, book, entry=False, statement=False):
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "tests.tickets.isolated_swing_step",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        out, err = await proc.communicate(
            json.dumps(
                dict(
                    position=pos.id,
                    now=t.isoformat(),
                    book=book,
                    entry=entry,
                    statement=statement,
                    accountBook=dict(orders=[], positions=[]),
                )
            ).encode()
        )
        assert proc.returncode == 0, err.decode()
        return json.loads(out)

    # Both allocated plans count against exposure at the first handoff.
    for j, pos in enumerate(sorted(positions, key=lambda x: x.terms["plan"]["rank"])):
        p = pos.terms["plan"]
        t = now + timedelta(seconds=j * 3)
        n = p["units"]
        book = dict(owned=0, orders={}, workingIds=[], activities=[])
        result = await step(pos, t, book, entry=True)
        assert len(result["sent"]) == 1, result
        cid = result["sent"][0]
        qty = 1 if j == 0 else n
        partial = qty < n
        base = dict(
            asset_id=p["asset"],
            symbol=p["symbol"],
            qty=str(qty),
            filled_qty="0",
            side="sell",
            time_in_force="gtc",
            extended_hours=False,
            status="new",
        )
        tp = base | dict(id=str(uuid4()), type="limit", limit_price=p["target"])
        sl = base | dict(id=str(uuid4()), type="stop", stop_price=p["stop"])
        parent = base | dict(
            id=str(uuid4()),
            client_order_id=cid,
            side="buy",
            type="limit",
            limit_price=p["limit"],
            order_class="bracket",
            legs=[tp, sl],
            qty=str(n),
            filled_qty=str(qty),
            status="partially_filled" if partial else "filled",
        )
        buy = dict(
            id=str(uuid4()),
            order_id=parent["id"],
            activity_type="FILL",
            symbol=p["symbol"],
            side="buy",
            qty=str(qty),
            price=p["limit"],
            transaction_time=t.isoformat(),
        )
        book.update(
            owned=qty,
            orders={cid: parent},
            workingIds=[tp["id"], sl["id"]] + ([parent["id"]] if partial else []),
            activities=[buy],
        )
        protected = await step(pos, t + timedelta(seconds=1), book)
        assert protected["state"] == "PROTECTED" and not protected["sent"], protected
        if partial:
            parent["status"] = "canceled"
        exit_leg, sibling, px = (tp, sl, p["target"]) if partial else (sl, tp, p["stop"])
        exit_leg.update(status="filled", filled_qty=str(qty))
        sibling["status"] = "canceled"
        book.update(
            owned=0,
            workingIds=[],
            activities=[
                buy,
                buy
                | dict(
                    id=str(uuid4()),
                    side="sell",
                    order_id=exit_leg["id"],
                    price=px,
                    transaction_time=(t + timedelta(seconds=2)).isoformat(),
                ),
            ],
        )
        flat = await step(pos, t + timedelta(seconds=2), book)
        assert flat["state"] == "CLOSED" and flat["observation"]["realizedNetUsd"] is None
        net = await step(pos, t + timedelta(seconds=2), book, statement=True)
        assert D(net["observation"]["realizedNetUsd"]) == qty * (D(px) - D(p["limit"])) - D(".03")


@pytest.mark.parametrize(
    "stop_after_claim,scenario",
    [
        (False, "competition"),
        (True, "competition"),
        (False, "missing"),
        (False, "no_signal"),
        (False, "free"),
        (False, "open0930"),
    ],
)
async def test_shared_sleeve_to_committed_bracket(
    original, engine, monkeypatch, stop_after_claim, scenario, tmp_path
):  # noqa: F811
    f, _, manifest, native, now = original
    at_open = scenario == "open0930"
    if at_open:
        now = now.replace(minute=30)
    desk = manifest["desk"]
    scope = settings.gate_scope
    from app.services import incident_journal

    incident_journal.provision(tmp_path, native)
    monkeypatch.setattr(settings, "PAPER_INCIDENT_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "MOMENTUM_STANDING_PAPER", True)
    monkeypatch.setattr(settings, "MOMENTUM_PAPER_AUTO", False)

    def migrate(cx):
        cfg = Config("alembic.ini")
        cfg.attributes["connection"] = cx
        command.upgrade(cfg, "head")

    async with engine.begin() as cx:
        await cx.run_sync(migrate)
    snap = dict(
        native=native,
        start=now,
        at=now,
        reconciled=True,
        availableCash="245",
        bookedCash="245",
        buyingPower="10000",
        accountEquity="185000",
        externalAssets=["legacy"],
        openOrderIds=[],
        holdings=[dict(assetId="legacy", symbol="AMZN")],
        orders=[],
        positions=[dict(asset_id="legacy", symbol="AMZN", qty="1000", market_value="184755")],
    )
    user = User(settings.OWNER_SUBJECT, None, scope)
    b = batch()
    # Same frozen rules; change only source observations. Two securities
    # tie technically; ticker decides rank, not input order or a chosen name.
    b = b.model_copy(
        update={
            "securities": tuple(
                s.model_copy(update={"ticker": ticker})
                for s, ticker in zip(b.securities, ("RIV", "ELM"))
            )
        }
    )
    if scenario == "no_signal":
        b = b.model_copy(
            update={
                "spy": tuple(
                    x.model_copy(update=dict(open=D(100), high=D(101), low=D(99), close=D(100)))
                    for x in b.spy
                )
            }
        )
    scan = m.scan(b)

    free = scenario in ("free", "open0930")

    async def fixture_terms(n, selections, at, **kwargs):
        assert n == native
        return {
            r["instrumentId"]: dict(
                sector=swing.free_paper.BUCKET if free else "TECH",
                feePolicy=swing.free_paper.VERSION if free else "fixture",
                sectorRef="fixture:d1",
                feeRef="fixture:f1",
                **fixture_card(),
                tickUsd=".01",
                validUntil=(at + timedelta(seconds=30)).isoformat(),
            )
            for r in selections
            if scenario != "missing" or r["symbol"] != "ELM"
        }

    monkeypatch.setattr(swing, "fetch_terms", fixture_terms)
    monkeypatch.setattr(
        swing.ranked,
        "archive",
        lambda day, *, complete: b if complete != free and day == b.session else None,
    )
    g = grant.policy(
        scope, desk, native, now - timedelta(days=1), True, admin=free, free=free, at_open=at_open
    )
    if free:

        async def fixture_login(db):
            pass

        monkeypatch.setattr(grant, "require_control_login", fixture_login)
        snap["availableCash"] = snap["bookedCash"] = "20000"
    probe_grant = g
    async with f.begin() as db:
        if at_open:
            issued = now - timedelta(days=1, minutes=1)
            probe_grant = grant.policy(scope, desk, native, issued, False, admin=True, at_open=True)
            await grant.enable(
                db,
                user,
                probe_grant,
                digest(probe_grant),
                admin_uid=501,
                now=issued,
                snap=snap | dict(at=issued, availableCash="50000", bookedCash="50000"),
            )
            await grant.disable(db, user, desk, native, digest(probe_grant), issued)
        await grant.enable(
            db,
            user,
            g,
            digest(g),
            snap=snap | dict(at=now - timedelta(days=1), availableCash="50000", bookedCash="50000"),
            now=now - timedelta(days=1),
            admin_uid=501 if free else None,
        )
        base = await db.scalar(text("select baseline from standing_sleeves"))
        with pytest.raises(ValueError, match="MECHANICAL_PROTECTION"):
            await swing.authority(db, desk, native, now)
        db.add(
            StrategyActivation(
                id="a",
                scope=scope,
                actor=user.id,
                mode="PAPER",
                account_id=desk,
                version=swing.ranked.VERSION,
                revision=1,
                active=True,
                next_check=now,
            )
        )
        db.add(
            DeskScan(
                id="scan",
                scope=scope,
                mode="PAPER",
                session=b.session,
                created=b.decisionAt,
                result=dict(
                    strategyVersion=swing.ranked.VERSION,
                    coverage="PARTIAL" if free else "COMPLETE",
                    status="COMPLETE",
                ),
                selections=[
                    dict(signalId=r["signalId"], instrumentId=r["assetId"], symbol=r["ticker"])
                    for r in scan["ranked"]
                ],
                evidence={
                    r["signalId"]: dict(snapshotId=scan["sourceDigest"]) for r in scan["ranked"]
                },
            )
        )
        await db.flush()
        db.add(
            ActivationRun(
                id="run",
                activation_id="a",
                scan_id="scan",
                session=b.session,
                revision=1,
                version=swing.ranked.VERSION,
                result={},
                observed=b.decisionAt,
            )
        )
    # Exercise the actual proof verifier with two independently classified broker
    # fixture snapshots; the only external inputs are offline observations and costs.
    t, parent, broker_book, clk, q, tr, _ = sample_case()
    terms = t["terms"]
    terms.update(
        desk=desk,
        native=native,
        scope=scope,
        activation=digest(probe_grant),
        generation=0,
        authorizationMode=grant.MODE,
    )
    terms["order"].update(standingPricing="ATR14_2R", tick=".01")
    if at_open:
        terms["order"].update(
            entryTiming=swing.timing.OPEN, validFrom=now.replace(second=0).isoformat()
        )
    if free:
        terms["order"]["underwriting"] = {"accountFeePlan": "UNVERIFIED"}
    terms["order"]["timeExit"].update(minPrice=".01", allowMarketFallback=False)
    tid = digest(terms)
    cid = "pv-" + tid[:40]
    t.update(
        id=tid,
        desk=desk,
        native=native,
        activation=digest(probe_grant),
        generation=0,
        client_id=cid,
    )
    parent["client_order_id"] = cid
    first = now - timedelta(seconds=2)
    broker_book.update(native=native, start=first)
    broker_book["activities"][0]["transaction_time"] = first.isoformat()
    protected, _ = validation_exit_recovery.classify(
        t, parent, broker_book, {}, {}, clk, q, tr, first
    )
    assert protected["state"] == "PROTECTED"
    tp, sl = parent["legs"]
    tp.update(status="filled", filled_qty="1")
    sl.update(status="canceled")
    broker_book.update(start=now, orders=[], positions=[])
    broker_book["activities"].append(
        broker_book["activities"][0]
        | dict(
            id="exec2",
            side="sell",
            order_id=tp["id"],
            price=tp["limit_price"],
            transaction_time=now.isoformat(),
        )
    )
    pending, _ = validation_exit_recovery.classify(t, parent, broker_book, {}, {}, clk, q, tr, now)
    assert pending["state"] == "FLAT_FEES_PENDING"
    monkeypatch.setitem(
        momentum_pnl.FINAL_FEES,
        (scope, desk, native, tid, digest(pending["executions"])),
        momentum_pnl.FinalFees("fixture:cost-statement", D(".10")),
    )
    final, _ = validation_exit_recovery.classify(t, parent, broker_book, {}, {}, clk, q, tr, now)
    assert final["state"] == ("FLAT_FEES_PENDING" if free else "CLOSED_RECONCILED")

    class ProofClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(grant, "datetime", ProofClock)
    async with f.begin() as db:
        kw = dict(
            s=scope,
            d=desk,
            n=native,
            g=digest(probe_grant),
            i=tid,
            c=cid,
            b=json.dumps(terms),
            at=now,
        )
        await db.execute(
            text("""insert into paper_validation_gates
            select scope,desk,native,0,:at,:g,baseline,'DISABLED'
            from standing_sleeves where native=:n"""),
            kw,
        )
        await db.execute(
            text("""insert into paper_validation_tickets
            (id,scope,desk,activation,generation,terms,expires,client_id)
            values(:i,:s,:d,:g,0,cast(:b as jsonb),:at,:c)"""),
            kw,
        )
        await db.execute(text("insert into standing_probes values(:n,:g,:i)"), kw)
        for evidence in (protected, final):
            await db.execute(
                text("""insert into standing_probe_samples(ticket,body)
                values(:i,cast(:b as jsonb))"""),
                dict(i=tid, b=json.dumps(evidence)),
            )
        proof = await grant.require_validation(db, scope, desk, native, free=free, at_open=at_open)
        if free:
            with pytest.raises(ValueError):
                await grant.require_validation(db, scope, desk, native)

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

    async def sample(n):
        assert n == native
        return snap

    def opening():
        return swing.opening(
            desk, native, sessions=f, clock=lambda: now, sample=sample, quotes=quotes
        )

    with pytest.raises(ValueError, match="CURRENT_SHARED_SLEEVE_HISTORY_REQUIRED"):
        await opening()
    snap["activities"] = broker_book["activities"]
    if not at_open:
        with pytest.raises(ValueError, match="INCOMPLETE_STANDING_SLEEVE_MINUTES"):
            async with f.begin() as db:
                await standing_sleeve.publish(db, desk, native, snap, now)
    for i in range(0 if at_open else 15, -1, -1):
        at = now - timedelta(minutes=i)

        async def sample_minute(n):
            assert n == native
            return snap | dict(at=at, start=at, activities=snap["activities"] if i == 0 else [])

        await standing_sleeve.capture(
            desk, native, sessions=f, sample=sample_minute, clock=lambda: at
        )
    async with f.begin() as db:
        await standing_sleeve.publish(db, desk, native, snap, now)
        projected = (await db.scalars(select(RiskSnapshot))).one().momentum_marks
        assert projected["mechanicalReceipt"] == proof and projected["baselineRef"] == digest(base)
        assert D(projected["equity"]) == D("25006.82")
        assert D(projected["freeSleeveCash"]) == D(
            "24657.40"
        )  # hold today's sell gross through T+1
    gids = await asyncio.gather(opening(), opening())
    assert sum(bool(x) for x in gids) == 1
    async with f() as db:
        opening_row = (await db.scalars(select(RankedOpening))).one()
        if free:
            positions = (await db.scalars(select(Position))).all()
            assert len(positions) == 2
            total = sum(D(p.terms["plan"]["limit"]) * p.terms["plan"]["units"] for p in positions)
            assert D(5000) < total <= D(8750)
            assert not await opening()
            await _replay_free_processes(positions, engine, native, now, settings)
            return
        if scenario == "no_signal":
            assert not opening_row.result["decisions"]
            assert not (await db.scalars(select(Position))).all()
            assert not (await db.scalars(select(MomentumWrite))).all()
            return
        pos = (await db.scalars(select(Position))).one()
        if scenario == "missing":
            skipped, chosen = opening_row.result["decisions"]
            assert (skipped["rank"], skipped["units"], skipped["reason"]) == (
                1,
                0,
                "INSTRUMENT_TERMS_MISSING",
            )
            assert chosen["rank"] == 2
        assert not opening_row.approval and pos.terms["plan"]["symbol"] == (
            "RIV" if scenario == "missing" else "ELM"
        )
        assert (
            pos.terms["plan"]["units"] == 2
        )  # actual uncommitted cash, no additional floor, sourced fee reserve
        assert await swing.permitted(db, pos, "ENTRY", now)
        assert not await swing.permitted(db, pos, "CLOSE", now)
    stream = momentum_updates.Wakeups()
    stream.changed(True, native)
    monkeypatch.setattr(momentum_updates, "updates", stream)

    async def inspect(p, claims, at):
        assert not claims
        return dict(
            owned=0,
            workingIds=[],
            orders={},
            activities=[],
            sessionClose=m.schedule(at.date(), at.date())[at.date()],
            isOpen=True,
            clockAt=at,
            bid=D(p["limit"]) - D(".01"),
            ask=D(p["limit"]),
            earningsDue=False,
            quoteUntil=at + timedelta(seconds=8),
        )

    sent = []
    if stop_after_claim:
        real_send = swing.fenced_send

        async def stop_first(engine, scope, send):
            async with f.begin() as db:
                assert await db.scalar(select(MomentumWrite.id))
                await grant.disable(db, user, desk, native, digest(g), now)
            await real_send(engine, scope, send)

        monkeypatch.setattr(swing, "fenced_send", stop_first)

    async def send(p, cmd, prewrite):
        async with f() as db:
            assert (await db.get(MomentumWrite, cmd["id"])).position_id == pos.id
        await prewrite()
        sent.append(cmd)

    await worker.cycle(
        pos.id, sessions=f, transport=SimpleNamespace(sample=inspect, send=send), clock=lambda: now
    )
    if stop_after_claim:
        assert not sent
        async with f() as db:
            assert (await db.get(Position, pos.id)).state == "RECONCILE"
        return
    assert [cmd["kind"] for cmd in sent] == ["ENTRY"]
    if scenario == "missing":
        # Fresh workers see only the committed entry and broker fixtures. A
        # partial buy cannot be counted as flat or submitted again on restart.
        from uuid import uuid4

        from sqlalchemy.ext.asyncio import async_sessionmaker

        p = pos.terms["plan"]
        t0 = now + timedelta(seconds=2)
        common = dict(
            asset_id=p["asset"],
            symbol=p["symbol"],
            time_in_force="gtc",
            extended_hours=False,
            filled_qty="0",
            qty="1",
            status="new",
            side="sell",
        )
        tp = common | dict(id=str(uuid4()), type="limit", limit_price=p["target"])
        sl = common | dict(id=str(uuid4()), type="stop", stop_price=p["stop"])
        parent = common | dict(
            id=str(uuid4()),
            client_order_id=sent[0]["id"],
            type="limit",
            limit_price=p["limit"],
            side="buy",
            status="partially_filled",
            qty="2",
            filled_qty="1",
            order_class="bracket",
            legs=[tp, sl],
        )
        buy = dict(
            id="fixture-buy",
            order_id=parent["id"],
            activity_type="FILL",
            symbol=p["symbol"],
            side="buy",
            qty="1",
            price=p["limit"],
            transaction_time=t0.isoformat(),
        )
        book = dict(
            orders={sent[0]["id"]: parent},
            activities=[buy],
            owned=1,
            workingIds=[x["id"] for x in (parent, tp, sl)],
            sessionClose=m.schedule(t0.date(), t0.date())[t0.date()],
            isOpen=True,
            clockAt=t0,
            earningsDue=False,
        )

        async def observed(plan, claims, _):
            assert list(claims) == [sent[0]["id"]]
            return book

        async def unexpected(*args):
            pytest.fail("restart attempted a second write")

        async def restart():
            await worker.cycle(
                pos.id,
                sessions=async_sessionmaker(engine, expire_on_commit=False),
                transport=SimpleNamespace(sample=observed, send=unexpected),
                clock=lambda: book["clockAt"],
            )
            async with f() as db:
                row = await db.get(Position, pos.id)
                return row.state, row.observation

        assert (await restart())[0] == "PROTECTED"
        parent["status"] = "canceled"
        tp.update(status="filled", filled_qty="1")
        sl["status"] = "canceled"
        t1 = t0 + timedelta(minutes=20)
        sell = buy | dict(
            id="fixture-sell",
            order_id=tp["id"],
            price=p["target"],
            side="sell",
            transaction_time=t1.isoformat(),
        )
        book.update(owned=0, activities=[buy, sell], clockAt=t1, workingIds=[])
        state, obs = await restart()
        assert state == "CLOSED" and obs["realizedNetUsd"] is None
        monkeypatch.setitem(
            momentum_pnl.FINAL_FEES,
            (scope, desk, native, pos.id, digest(obs["executions"])),
            momentum_pnl.FinalFees("fixture-swing-statement", D(".03")),
        )
        state, obs = await restart()
        assert D(obs["realizedNetUsd"]) == D(p["target"]) - D(p["limit"]) - D(".03")
        return
    # One covered fill, one still executable parent share. Independently
    # recompute cash, sector notional, heat and slot from the real ledger path.
    p = pos.terms["plan"]
    later = now + timedelta(seconds=2)
    lim = D(p["limit"])
    parent = dict(
        id="native-parent",
        client_order_id=sent[0]["id"],
        asset_id=p["asset"],
        symbol=p["symbol"],
        side="buy",
        type="limit",
        limit_price=p["limit"],
        qty="2",
        filled_qty="1",
        status="partially_filled",
    )
    common = dict(
        asset_id=p["asset"],
        symbol=p["symbol"],
        side="sell",
        qty="1",
        filled_qty="0",
        status="new",
        time_in_force="gtc",
        extended_hours=False,
    )
    legs = [
        common | dict(id="native-tp", type="limit", limit_price=p["target"]),
        common | dict(id="native-sl", type="stop", stop_price=p["stop"]),
    ]
    fill = dict(
        id="swing-execution",
        order_id=parent["id"],
        symbol=p["symbol"],
        activity_type="FILL",
        side="buy",
        price=p["limit"],
        qty="1",
        transaction_time=later.isoformat(),
    )
    executions = {fill["id"]: digest([fill["order_id"], "1", p["limit"], fill["transaction_time"]])}
    matched = snap | dict(
        at=later,
        start=later,
        activities=[*snap["activities"], fill],
        positions=[
            *snap["positions"],
            dict(asset_id=p["asset"], symbol=p["symbol"], qty="1", market_value=str(lim + 1)),
        ],
        orders=[parent, *legs],
        openOrderIds=[r["id"] for r in [parent, *legs]],
        externalAssets=[*snap["externalAssets"], p["asset"]],
    )
    async with f() as db:
        current = await db.get(Position, pos.id)
        current.state = "PROTECTED"
        current.observation = dict(
            owned=1,
            protected=1,
            at=later.isoformat(),
            executions=executions,
            entryParent=parent,
            nativeOrders={parent["client_order_id"]: parent["id"]},
            nativeChildren={parent["client_order_id"]: [r["id"] for r in legs]},
            workingIds=matched["openOrderIds"],
        )
        await db.flush()
        with pytest.raises(ValueError, match="ACTUAL_OPEN_FEES"):
            await standing_sleeve.portfolio(db, desk, native, proof, matched, base)
        monkeypatch.setitem(
            momentum_pnl.FINAL_FEES,
            (scope, desk, native, pos.id, digest(executions)),
            momentum_pnl.FinalFees("fixture:partial-statement", D(".10")),
        )
        mark = await standing_sleeve.portfolio(db, desk, native, proof, matched, base)
        assert mark["occupiedSleeveAssets"] == [p["asset"]]
        estimate = D(p["feeBoundUsd"])
        assert estimate == D("0.01") * int(5000 / lim)
        assert D(mark["reservedAccountCash"]) == lim + estimate
        assert D(mark["freeSleeveCash"]) == D("24657.40") - 2 * lim - estimate - D(".10")
        assert D(mark["sectorExposure"]["TECH"]) == 2 * lim + 1
        assert D(mark["openAndReservedRisk"]) == 2 * (lim - D(p["stop"])) + 1 + estimate
        legs[1]["status"] = "held"
        with pytest.raises(ValueError, match="NATIVE_COVERAGE"):
            await standing_sleeve.portfolio(db, desk, native, proof, matched, base)
        await db.rollback()
    async with f.begin() as db:
        await grant.disable(db, user, desk, native, digest(g), now)
        with pytest.raises(ValueError, match="DISABLED"):
            await swing.permitted(db, pos, "ENTRY", now)

        async def unavailable(*args):
            raise ValueError("FRESH_RECONCILED_PROBE_REQUIRED")

        monkeypatch.setattr(grant, "require_validation", unavailable)
        assert await swing.permitted(db, pos, "CANCEL_PARENT", now)
        assert await swing.permitted(db, pos, "CLOSE", now + timedelta(days=8))
        assert not await swing.permitted(db, pos, "CLOSE", now + timedelta(days=23))
        await db.execute(text("update trading_gates set gate_status='FROZEN' where id=1"))
        with pytest.raises(ValueError, match="GATE_OR_ACCOUNT"):
            await swing.permitted(db, pos, "CANCEL_PARENT", now)
