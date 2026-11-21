"""Synthetic exchange observations; no credentials, market data service, or broker."""

from collections import Counter
from datetime import date, datetime, time, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import settings
from app.models.momentum import MomentumSessionLedger
from app.research import alt_mom as m
from app.research import momentum_portfolio as port
from app.research.momentum_bracket import PROFILE
from app.services.momentum_lifecycle import next_step
from app.services.momentum_replay_store import store
from tests.research.test_momentum_portfolio import following, sample


def scenario():
    study = sample()
    base = study.days[0]
    q = base.opening[0]
    symbols = ("GAP", "HALT", "LATE", "TARGET", "TIME")
    securities = tuple(
        base.signal.securities[0].model_copy(update=dict(assetId=s, ticker=s)) for s in symbols
    )
    signal = base.signal.model_copy(update=dict(securities=securities))

    def tick(s, at, bid, qty=100):
        return port.Tick(
            assetId=s, at=at, bid=bid, ask=bid + D(".02"), trade=bid, askShares=qty, bidShares=qty
        )

    t = q.asOf
    quotes = tuple(
        q.model_copy(
            update=dict(assetId=s, sector=s, validUntil=t if s == "LATE" else q.validUntil)
        )
        for s in symbols
    )
    tape = [
        tick(s, t + timedelta(seconds=1), D("113.18"), 2 if s == "TARGET" else 100)
        for s in ("GAP", "TARGET", "TIME")
    ] + [tick(s, t + timedelta(seconds=2), D(114)) for s in ("GAP", "TIME")]
    # A target print while the parent is partial and its children held cannot sell.
    tape += [
        tick("TARGET", t + timedelta(seconds=2), D(150)),
        tick("TARGET", t + timedelta(minutes=16), D(114)),
    ]
    marks = {s: D(114) for s in ("GAP", "TARGET", "TIME")}
    day = base.model_copy(
        update=dict(
            signal=signal,
            opening=quotes,
            tape=tuple(tape),
            coveredAssets=symbols,
            closingMarks=marks,
            haltedAssets=("HALT",),
            lostEntryAcks=("GAP",),
        )
    )
    days = [day]
    for n in range(2, 17):
        day = following(day)
        now = datetime.combine(day.session, time(9, 45), m.ET)
        quotes = tuple(
            q.model_copy(
                update=dict(
                    assetId=s, asOf=now, receivedAt=now, validUntil=now + timedelta(seconds=1)
                )
            )
            for s in marks
        )
        tape = ()
        if n == 2:
            tape = (
                tick("GAP", now + timedelta(seconds=1), D(85)),
                tick("TARGET", now + timedelta(seconds=1), D(150)),
            )
        elif n == 15:
            tape = (tick("TIME", m.exit_window(day.session)[0] + timedelta(seconds=1), D(115)),)
        day = day.model_copy(
            update=dict(opening=quotes, tape=tape, haltedAssets=(), lostEntryAcks=())
        )
        days.append(day)
    return study.model_copy(update=dict(days=tuple(days), executionProfile=PROFILE))


async def test_rank_to_cash_settlement_and_persisted_claim_recovery(engine, monkeypatch):
    for k, v in dict(
        ENVIRONMENT="test", TRADING_MODE="PAPER", INSTALLATION_ID="simulation"
    ).items():
        monkeypatch.setattr(settings, k, v)
    study = scenario()
    result = port.replay(study)
    assert m.scan(study.days[0].signal)["entrySession"] == "2026-11-23"
    events = result["events"]
    assert [(e["assetId"], e["reason"]) for e in events if e["state"] == "SKIPPED"][:2] == [
        ("HALT", "SESSION_HALTED"),
        ("LATE", "EXECUTABLE_QUOTE_UNKNOWN"),
    ]
    plans = {p["assetId"]: p for p in result["plans"].values()}
    assert list(plans) == ["GAP", "TARGET", "TIME"]
    executions = {t["assetId"]: t["exit"] for t in result["trades"]}
    assert executions == {"GAP": "STOP", "TARGET": "TARGET", "TIME": "TIME"}
    assert all(
        pr["owned"] == pr["protectedQty"]
        for pr in result["equityCurve"][0]["positionLedger"].values()
    )
    assert any(
        e["state"] == "BRACKET_PARTIAL_UNPROTECTED" and e["owned"] == 2 and e["protectedQty"] == 0
        for e in events
    )
    assert Counter(e["command"]["kind"] for e in events if e["state"] == "MODELED_CLAIM") == {
        "ENTRY": 3,
        "CANCEL_PARENT": 1,
        "OCO": 1,
        "CANCEL_GROUP": 1,
        "CLOSE": 1,
    }
    n, k = plans["GAP"]["units"], plans["TIME"]["units"]
    cost = (n + 2 + k) * D("113.22")
    sales = n * D("84.98") + 2 * (D(plans["TARGET"]["targetUsd"]) - D(".01"))
    first, second, third = result["equityCurve"][:3]
    target_orders = first["positionLedger"]["TARGET"]["protectionOrders"]
    assert sorted((o["qty"], o["state"]) for o in target_orders) == [
        (2, "new"),
        (2, "new"),
        (29, "canceled"),
        (29, "canceled"),
    ]
    assert D(first["settledCash"]) == D(25000) - cost
    assert D(second["unsettledProceeds"]) == sales
    assert D(third["settledCash"]) == D(first["settledCash"]) + sales
    final = D(25000) - cost + sales + k * D("114.98")
    last = result["equityCurve"][-1]
    assert last["openPositions"] == 0 and D(last["unsettledProceeds"]) == 0
    assert D(last["equity"]) == D(last["settledCash"]) == final
    assert sum(D(t["netUsd"]) for t in result["trades"]) == final - D(25000)

    sessions = async_sessionmaker(engine)
    async with sessions.begin() as db:
        await store(db, result, through=study.days[0].session)
    # New session with no simulator memory. Recover from the stored entry claim
    # and first modeled client-ID readback. A second submission is forbidden.
    async with sessions.begin() as db:
        rows = (
            await db.scalars(select(MomentumSessionLedger).order_by(MomentumSessionLedger.session))
        ).all()
        assert len(rows) == 1 and rows[0].receipt["session"] == first
        saved = rows[0].receipt["events"]
        (ack,) = [e for e in saved if e["state"] == "MODELED_ACK_LOST"]
        (claim,) = [
            e["command"] for e in saved if e.get("command", {}).get("id") == ack["clientId"]
        ]
        plan, book = ack["plan"].copy(), ack["lookup"].copy()
        for key in ("approvedFrom", "expires", "entryAt", "entryDeadline", "cancelAt"):
            plan[key] = datetime.fromisoformat(plan[key])
        plan["session15"] = date.fromisoformat(plan["session15"])
        for key in ("clockAt", "sessionClose", "quoteUntil"):
            book[key] = datetime.fromisoformat(book[key])
        book["bid"], book["ask"] = D(book["bid"]), D(book["ask"])
        assert next_step(plan, book, {claim["id"]: claim}, book["clockAt"]) == (
            "ENTRY_WORKING",
            None,
        )
        await store(db, port.replay(study))
        assert await db.scalar(text("select count(*) from momentum_simulation_sessions")) == 16
        end = await db.get(
            MomentumSessionLedger,
            (settings.gate_scope, result["inputDigest"], study.days[-1].session),
        )
        assert end.receipt["session"] == last and end.receipt["executionProfile"] == PROFILE
        assert await db.scalar(text("select count(*) from momentum_oco_attempts")) == 0
    async with sessions.begin() as db:
        await store(db, result)
    result["equityCurve"][0] = first | {"settledCash": "25000"}
    with pytest.raises(ValueError, match="MOMENTUM_REPLAY_CONFLICT"):
        async with sessions.begin() as db:
            await store(db, result)


def test_halted_tape_cannot_be_scored():
    s = sample()
    day = s.days[0].model_copy(update=dict(haltedAssets=("other",)))
    with pytest.raises(ValueError, match="HALTED_ASSET_HAS_EXECUTABLE_TAPE"):
        port.replay(s.model_copy(update=dict(days=(day,), executionProfile=PROFILE)))


def test_gap_before_opening_latches_and_blocks_next_ranked_entry():
    study = scenario()
    first, day = study.days[:2]
    # Synthetic new breakout at the next close, independently ranked. A crash at
    # 09:31 in yesterday's holding makes today's fresh quote unusable for new risk.
    candidate = next(s for s in day.signal.securities if s.ticker == "LATE")
    last = candidate.bars[-1].model_copy(
        update=dict(open=D(118), low=D(117), close=D(119), high=D(120), volume=2_000_000)
    )
    signal = day.signal.model_copy(
        update=dict(
            securities=tuple(
                s if s is not candidate else s.model_copy(update=dict(bars=s.bars[:-1] + (last,)))
                for s in day.signal.securities
            )
        )
    )
    assert [r["ticker"] for r in m.scan(signal)["ranked"]] == ["LATE"]
    gap, target = day.tape
    gap = gap.model_copy(
        update=dict(at=gap.at - timedelta(minutes=14), bid=D(1), ask=D("1.02"), trade=D(1))
    )
    quote = day.opening[0].model_copy(
        update=dict(assetId="LATE", sector="LATE", bid=D(119), ask=D("119.02"))
    )
    day = day.model_copy(
        update=dict(signal=signal, tape=(gap, target), opening=day.opening + (quote,))
    )
    result = port.replay(study.model_copy(update=dict(days=(first, day))))
    assert result["equityCurve"][-1]["drawdownLatched"]
    assert any(
        e["assetId"] == "LATE" and e.get("reason") == "DRAWDOWN_REAUTHORIZATION_REQUIRED"
        for e in result["events"]
    )
