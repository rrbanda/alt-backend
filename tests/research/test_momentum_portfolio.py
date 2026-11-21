from datetime import datetime, timedelta
from decimal import Decimal as D

import pytest

from app.research import alt_mom as m
from app.research import momentum_portfolio as port
from tests.research.test_alt_mom import batch


def sample():
    b = batch()
    d = datetime(2026, 11, 23, 9, 45, tzinfo=m.ET)
    q = m.OpeningQuote(
        assetId="other",
        asOf=d,
        receivedAt=d,
        validUntil=d + timedelta(seconds=2),
        bid="113.18",
        ask="113.20",
        tick=".01",
        sector="TECH",
        feeBound="1",
        sourceRef="fixture:quote",
    )

    def tick(n, bid, ask, trade=None, qty=1):
        return port.Tick(
            assetId="other",
            at=d + timedelta(seconds=n),
            bid=bid,
            ask=ask,
            trade=trade,
            bidShares=qty,
            askShares=qty,
        )

    tape = (
        tick(1, "113.18", "113.20"),
        tick(2, "113.18", "113.20"),
        tick(901, "115", "115.01"),
        tick(910, "150", "150.1", qty=5),
    )
    day = port.Day(
        signal=b,
        session=d.date(),
        opening=(q,),
        tape=tape,
        earnings=(),
        coveredAssets=("other", "old-listing"),
        closingMarks={},
        tapeRef="fixture:complete",
        actionsRef="fixture:none",
        actionAffectedAssets=(),
    )
    return port.Study(
        strategyId=m.ID,
        version=m.VERSION,
        startingCash="25000",
        assumptions=port.Assumptions(
            perShareFee=".01",
            adverseSlipUsd=".01",
            entryDelayMs=5,
            protectionDelayMs=5,
            cancelDelayMs=100,
            costSourceRef="fixture",
        ),
        days=(day,),
    )


def following(day):
    b = day.signal
    d = day.session
    session = m.schedule(b.warmupStart, d)[d]

    def append(rows):
        return rows + (rows[-1].model_copy(update=dict(session=d, knownAt=session)),)

    signal = b.model_copy(
        update=dict(
            session=d,
            decisionAt=session + timedelta(seconds=1),
            spy=append(b.spy),
            securities=tuple(s.model_copy(update=dict(bars=append(s.bars))) for s in b.securities),
        )
    )
    dates = [x for x in m.schedule(d, d) if x > d]
    return day.model_copy(update=dict(signal=signal, session=dates[0], opening=(), tape=()))


def test_full_trade_settles_t1_and_is_deterministic():
    st = sample()
    d = st.days[0]
    st = st.model_copy(update=dict(days=(d, following(d))))
    result = port.replay(st)
    assert result == port.replay(st)
    states = [r["state"] for r in result["events"]]
    assert states.count("ENTRY_PARTIAL") == 2 and "PROTECTION_CONFIRMED" in states
    assert (
        states.index("ENTRY_REMAINDER_CANCELED")
        < states.index("EXIT_FILLED")
        < states.index("CLOSED")
    )
    first, last = result["equityCurve"]
    assert D(first["settledCash"]) == D("25000") - 2 * D("113.22")
    assert D(first["unsettledProceeds"]) > 0 and D(last["unsettledProceeds"]) == 0
    assert D(last["settledCash"]) == D("25000") + D(result["trades"][0]["netUsd"])
    assert result["trades"][0]["exit"] == "TARGET"


@pytest.mark.parametrize("why", ["TIME", "EARNINGS"])
def test_carry_into_scheduled_exit_uses_regular_close_including_short_session(why):
    st = sample()
    day = st.days[0]
    days = [day.model_copy(update=dict(tape=day.tape[:2], closingMarks={"other": D("114")}))]
    n = 4 if why == "EARNINGS" else 15
    while len(days) < n:
        day = following(days[-1])
        d = day.session
        cal = m.schedule(d, d)
        mark = day.signal.securities[-1].bars[-1].close
        t = datetime(d.year, d.month, d.day, 9, 45, tzinfo=m.ET)
        q = (
            st.days[0]
            .opening[0]
            .model_copy(update=dict(asOf=t, receivedAt=t, validUntil=t + timedelta(seconds=1)))
        )
        due = cal[d] - timedelta(minutes=15)
        tick = port.Tick(
            assetId="other",
            at=due + timedelta(seconds=1),
            bid=mark,
            ask=mark + D(".01"),
            bidShares=100,
            askShares=100,
        )
        updates = (
            (port.EarningsUpdate(assetId="other", knownAt=t, eventSession=sorted(cal)[1]),)
            if len(days) == 3 and why == "EARNINGS"
            else ()
        )
        day = day.model_copy(
            update=dict(opening=(q,), tape=(tick,), earnings=updates, closingMarks={"other": mark})
        )
        days.append(day)
    result = port.replay(st.model_copy(update=dict(days=tuple(days))))
    assert len(result["trades"]) == 1 and result["trades"][0]["exit"] == why
    (cancel,) = [e for e in result["events"] if e["state"] == "EXIT_CANCEL_REQUESTED"]
    assert datetime.fromisoformat(cancel["at"]).astimezone(m.ET).strftime("%H:%M") == (
        "12:45" if why == "EARNINGS" else "15:45"
    )


def test_incomplete_tape_and_unhandled_corporate_actions_never_score():
    s = sample()
    d = s.days[0]
    for fields in [dict(coveredAssets=()), dict(actionAffectedAssets=("other",))]:
        with pytest.raises(ValueError):
            port.replay(s.model_copy(update=dict(days=(d.model_copy(update=fields),))))


def test_native_pair_only_confirms_two_working_legs_for_actual_fill():
    from uuid import uuid4

    from app.brokers.momentum_oco import sell_pair, working_pair

    asset = str(uuid4())

    def pair(fill):
        return sell_pair(
            account="desk",
            leg="parent",
            execution=fill,
            asset=asset,
            symbol="EX",
            units=2,
            stop=D("95"),
            target=D("110"),
            tick=D(".01"),
        )

    tp = pair("fill:1")
    assert tp == pair("fill:1") and tp["client_order_id"] != pair("fill:2")["client_order_id"]
    common = dict(
        asset_id=asset,
        qty="2",
        symbol="EX",
        side="sell",
        time_in_force="gtc",
        extended_hours=False,
        status="new",
        filled_qty="0",
    )
    stop = common | dict(type="stop", id=str(uuid4()), stop_price="95", limit_price=None)
    parent = common | dict(
        id=str(uuid4()),
        type="limit",
        order_class="oco",
        client_order_id=tp["client_order_id"],
        limit_price="110",
        legs=[stop],
    )
    assert working_pair(tp, asset, parent, 2, 2)["confirmedProtectedQty"] == 2
    for wrong in [
        parent | dict(legs=[]),
        parent | dict(legs=[stop | dict(status="pending_new")]),
        parent | dict(legs=[stop | dict(type="stop_limit")]),
        parent | dict(asset_id=str(uuid4())),
    ]:
        with pytest.raises(ValueError):
            working_pair(tp, asset, wrong, 2, 2)


def test_portfolio_command_reproduces_net_trade(tmp_path):
    import json

    from scripts.replay_alt_mom import replay

    s = sample()
    p = tmp_path / "bundle"
    p.write_text(s.model_dump_json())
    path = replay(p, tmp_path / "receipts", portfolio=True)
    r = json.loads(path.read_bytes())
    assert r["trades"][0]["signalId"] in r["plans"] and r["kind"] == "MODELED_PORTFOLIO_REPLAY"
    assert replay(p, tmp_path / "receipts", portfolio=True) == path


def test_overnight_gap_stop_books_actual_bid_and_t1_proceeds():
    study = sample()
    base = study.days[0]
    first = base.model_copy(update=dict(tape=base.tape[:2], closingMarks={"other": D("113.20")}))
    second = following(first)
    t = datetime.combine(second.session, datetime.min.time(), m.ET).replace(hour=9, minute=30)
    gap = port.Tick(
        assetId="other", at=t, bid="90", ask="90.01", trade="90", bidShares=10, askShares=10
    )
    r = port.replay(
        study.model_copy(update=dict(days=(first, second.model_copy(update=dict(tape=(gap,))))))
    )
    (tr,) = r["trades"]
    assert tr["exit"] == "STOP" and D(tr["netR"]) < -1
    assert D(r["equityCurve"][-1]["unsettledProceeds"]) == 2 * (D("89.99") - D(".01"))


@pytest.mark.parametrize("fault", ["failedProtection", "unknownProtection", "rejectedEntries"])
def test_no_favorable_fill_or_confirmation_on_adapter_fault(fault):
    s = sample()
    d = s.days[0].model_copy(update={fault: ("other",), "closingMarks": {"other": D("114")}})
    r = port.replay(s.model_copy(update=dict(days=(d,))))
    assert not r["trades"]
    if fault == "rejectedEntries":
        assert not r["equityCurve"][0]["positionLedger"]
    else:
        assert r["newExposureFrozen"] and r["incidents"][0]["severity"] == "CRITICAL"
        p = r["equityCurve"][0]["positionLedger"]["other"]
        assert (p["owned"], p["protectedQty"]) == (2, 0)


def test_cutoff_pending_does_not_cancel_working_exits():
    s = sample()
    first = s.days[0].model_copy(
        update=dict(tape=s.days[0].tape[:3], closingMarks={"other": D(114)})
    )
    d = following(first)
    due, cutoff = m.exit_window(d.session)
    q = first.opening[0]
    t = datetime.combine(d.session, datetime.min.time(), m.ET).replace(hour=9, minute=45)
    # Earnings revision is first observed exactly at cutoff. No sell or DELETE is allowed.
    d = d.model_copy(
        update=dict(
            opening=(
                q.model_copy(
                    update=dict(asOf=t, receivedAt=t, validUntil=t + timedelta(seconds=1))
                ),
            ),
            earnings=(
                port.EarningsUpdate(
                    assetId="other",
                    knownAt=cutoff,
                    eventSession=sorted(m.schedule(d.session, d.session))[1],
                ),
            ),
        )
    )
    r = port.replay(s.model_copy(update=dict(days=(first, d))))
    assert r["newExposureFrozen"] and not any(
        e["state"] == "EXIT_CANCEL_REQUESTED" for e in r["events"]
    )
    p = r["equityCurve"][-1]["positionLedger"]["other"]
    assert (p["status"], p["owned"], p["protectedQty"]) == ("EXIT_PENDING", 2, 2)


def test_calendar_holiday_and_dst_weekend():
    from datetime import date

    assert (
        m.exit_window(date(2026, 3, 6))[0].hour == 20
        and m.exit_window(date(2026, 3, 9))[0].hour == 19
    )
    with pytest.raises(ValueError, match="NOT_A_REGULAR_SESSION"):
        m.exit_window(date(2026, 11, 26))
