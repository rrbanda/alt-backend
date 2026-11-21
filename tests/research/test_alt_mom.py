from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from app.research import alt_mom as m
from scripts.replay_alt_mom import replay


def batch():
    end = date(2026, 11, 20)
    cal = m.schedule(date(2025, 1, 1), end)
    dates = [d for d in cal if d <= end][-252:]

    def series(strong):
        bars = []
        for i, d in enumerate(dates):
            p = D(60) + D(i) * (D(".20") if strong else D(".01"))
            if strong and i == 251:
                p += 3
            bars.append(
                m.Bar(
                    session=d,
                    knownAt=cal[d],
                    open=p,
                    high=p + 1,
                    low=p - 1,
                    close=p,
                    volume=1250000 if i == 251 else 1000000,
                )
            )
        return tuple(bars)

    s = m.Security(
        assetId="old-listing",
        ticker="ZZ",
        kind="COMMON_STOCK",
        usListed=True,
        knownAt=cal[dates[0]],
        earningsKnownAt=cal[end],
        earningsCoverageThrough=end + timedelta(days=30),
        scheduledEarnings=(),
        bars=series(True),
    )
    return m.Batch(
        session=end,
        decisionAt=cal[end] + timedelta(seconds=1),
        universeAsOf=cal[end],
        warmupStart=dates[0],
        barsRef="fixture:bars",
        earningsRef="fixture:calendar",
        universeRef="fixture:dated-master",
        adjustment="POINT_IN_TIME_SPLIT_CONSISTENT",
        spy=series(False),
        securities=(s, s.model_copy(update=dict(ticker="AA", assetId="other"))),
    )


def test_frozen_replay_breakout_ranking_and_holiday(tmp_path):
    b = batch()
    r = m.scan(b)
    assert [i["ticker"] for i in r["ranked"]] == ["AA", "ZZ"]
    assert r["entrySession"] == "2026-11-23" and r["session15"] == "2026-12-14"
    p = tmp_path / "bundle"
    p.write_text(b.model_dump_json())
    assert replay(p, tmp_path / "receipts") == replay(p, tmp_path / "receipts")
    assert len(list((tmp_path / "receipts").iterdir())) == 1


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("earn", "EARNINGS_SOON"),
        ("late", "BAR_COVERAGE_OR_VINTAGE_INVALID"),
        ("missing", "BAR_COVERAGE_OR_VINTAGE_INVALID"),
        ("unknown", "EARNINGS_UNKNOWN"),
        ("fund", "OUTSIDE_UNIVERSE"),
        ("volume", "VOLUME"),
    ],
)
def test_no_selection_from_missing_or_future_facts(fault, reason):
    b = batch()
    s = b.securities[0]
    bars = s.bars
    update = {
        "earn": dict(scheduledEarnings=(date(2026, 12, 2),)),
        "unknown": dict(earningsCoverageThrough=b.session),
        "late": dict(
            bars=bars[:-1]
            + (bars[-1].model_copy(update=dict(knownAt=b.decisionAt + timedelta(seconds=1))),)
        ),
        "missing": dict(bars=bars[:110] + bars[111:]),
        "fund": dict(kind="ETF"),
        "volume": dict(bars=bars[:-1] + (bars[-1].model_copy(update=dict(volume=1249999)),)),
    }[fault]
    r = m.scan(b.model_copy(update=dict(securities=(s.model_copy(update=update),))))
    assert not r["ranked"] and reason in r["evaluated"][0]["reasons"]


def test_cap_and_portfolio_headrooms():
    assert m.planned_prices(D(100), D(2), D("100.44"), D("100.50"), D(".01")) == (
        D("100.50"),
        D("96.50"),
        D("108.50"),
    )
    with pytest.raises(ValueError, match="PRICE_OR_SPREAD"):
        m.planned_prices(D(100), D(2), D(100), D("100.51"), D(".01"))
    for e, n in [(10000, 10), (25000, 25), (50000, 50), (100000, 100)]:
        assert m.shares(D(e), D(100), D(95), D(e), D(0), D(0), 0, D(0)) == n
    for cash, sector, heat, slots in [
        (99, 0, 0, 0),
        (25000, 8750, 0, 0),
        (25000, 0, 500, 0),
        (25000, 0, 0, 5),
    ]:
        assert m.shares(D(25000), D(100), D(95), D(cash), D(sector), D(heat), slots, D(1)) == 0


def test_path_ambiguity_gap_and_latched_drawdown():
    b = batch().spy[-1].model_copy(update=dict(open=D(100), low=D(92), high=D(111), close=D(99)))
    assert m.exit_bar(b, D(95), D(110)) == ("AMBIGUOUS_STOP_FIRST", D(95))
    assert m.exit_bar(b.model_copy(update=dict(open=D(92))), D(95), D(110)) == ("GAP_STOP", D(92))
    assert m.entry_pause(D(98), D(100), D(101), False) == "DAILY_LOSS_PAUSE"
    assert m.entry_pause(D(92), D(94), D(100), False) == "DRAWDOWN_REAUTHORIZATION_REQUIRED"
    assert m.entry_pause(D(101), D(100), D(101), True) == "DRAWDOWN_REAUTHORIZATION_REQUIRED"


def test_allocate_uses_rank_and_shared_remaining_slot_only():
    from datetime import datetime

    b = batch()
    t = datetime(2026, 11, 23, 9, 45, tzinfo=m.ET)
    quotes = tuple(
        m.OpeningQuote(
            assetId=s.assetId,
            asOf=t - timedelta(seconds=1),
            receivedAt=t,
            validUntil=t + timedelta(seconds=1),
            bid="113.18",
            ask="113.20",
            tick=".01",
            sector="TECH",
            feeBound="1",
            sourceRef="fixture:quote",
        )
        for s in b.securities
    )
    book = m.OpeningBook(
        startingEquity="25000",
        equity="25000",
        priorCloseEquity="25000",
        peakEquity="25000",
        drawdownLatched=False,
        availableSettledCash="25000",
        openStopRisk="0",
        occupiedAssets=("1", "2", "3", "4"),
        sectorExposure={"TECH": "0"},
        sourceRef="fixture:book",
    )

    def run(quotes):
        return m.allocate(b, t, quotes, book, regime_confirmed=True)["decisions"]

    first, second = run(quotes)
    assert (first["ticker"], first["state"], second["reason"]) == (
        "AA",
        "MODELED_ENTRY_PLAN",
        "PORTFOLIO_CAPACITY",
    )
    expired = quotes[1].model_copy(update=dict(validUntil=t))
    first, second = run((quotes[0], expired))
    assert (
        first["reason"] == "EXECUTABLE_QUOTE_UNKNOWN"
        and second["ticker"] == "ZZ"
        and second["units"] > 0
    )
    with pytest.raises(ValueError, match="0945"):
        m.allocate(b, t + timedelta(days=1), quotes, book, regime_confirmed=True)


def test_due_exit_reconciles_fill_during_cancel_and_never_rearms():
    target = m.SellLeg(
        nativeId="t", parentId="p", role="TARGET", state="WORKING", qty=10, executed=0
    )
    stop = target.model_copy(update=dict(nativeId="s", role="STOP"))

    def step(**kw):
        return m.due_exit_step(
            **(
                dict(
                    parent_id="p",
                    parent_terminal=True,
                    bought=10,
                    owned=10,
                    sells=[target, stop],
                    working_sell_ids={"t", "s"},
                    cancel_claims=set(),
                    close_claimed=False,
                    authorized=True,
                    before_cutoff=True,
                    due=True,
                )
                | kw
            )
        )

    assert step() == ("CANCEL_OWN_EXIT", "t")
    assert step(cancel_claims={"t"})[0] == "RECONCILE_CANCELLATION"
    assert step(working_sell_ids={"other"})[0] == "OWNERSHIP_OR_ORDER_UNKNOWN"
    after = [
        target.model_copy(update=dict(state="CANCELED", executed=4)),
        stop.model_copy(update=dict(state="CANCELED")),
    ]
    assert step(owned=6, sells=after, working_sell_ids=set(), cancel_claims={"t", "s"}) == (
        "SELL_VERIFIED_REMAINDER_WITH_GAP",
        6,
    )
    assert step(close_claimed=True)[0] == "LOOKUP_CLOSING_SELL"
    assert step(before_cutoff=False)[0] == "EXIT_PENDING"


def test_replay_measures_gap_through_confirmed_remainder_fill():
    from datetime import datetime

    t = datetime(2026, 11, 27, 12, 52, tzinfo=m.ET)
    target = m.SellLeg(
        nativeId="tp", parentId="p", role="TARGET", state="WORKING", qty=5, executed=0
    )
    stop = target.model_copy(update=dict(nativeId="sl", role="STOP"))

    def obs(n, legs, owned, **kw):
        return m.TimedExitObservation(
            at=t + timedelta(seconds=n),
            sourceRef=f"fixture:{n}",
            parentTerminal=True,
            bought=5,
            owned=owned,
            exits=legs,
            workingSellIds=tuple(s.nativeId for s in legs if s.state == "WORKING"),
            authorized=True,
            **kw,
        )

    tc = target.model_copy(update=dict(state="CANCELED", executed=2))
    sc = stop.model_copy(update=dict(state="CANCELED"))
    rows = [
        obs(0, (target, stop), 5),
        obs(1, (tc, stop), 3),
        obs(2, (tc, sc), 3),
        obs(3, (tc, sc), 3),
        obs(4, (tc, sc), 0, closingFilled=3, closingFillRef="fixture:fill"),
    ]
    r = m.exit_trace("p", t, t + timedelta(minutes=1), rows)
    assert [x["action"] for x in r["events"]] == [
        "CANCEL_OWN_EXIT",
        "CANCEL_OWN_EXIT",
        "SELL_VERIFIED_REMAINDER_WITH_GAP",
        "LOOKUP_CLOSING_SELL",
        "FLAT",
    ]
    assert r["gapStart"] == rows[1].at.isoformat() and r["gapEnd"] == rows[-1].at.isoformat()
    pending = m.exit_trace("p", t, t + timedelta(seconds=2), rows[:3])
    assert pending["finalState"] == "EXIT_PENDING" and pending["gapEnd"] is None
