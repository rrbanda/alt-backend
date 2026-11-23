from datetime import datetime, timedelta
import pytest
from app.research import alt_mom as m, entry_timing as t
from tests.research.test_alt_mom import batch


@pytest.mark.parametrize(
    "elapsed,clock,quote,passes",
    [
        (0, 0, 0, True),
        (0.5, 0, -0.01, False),
        (0.5, -0.1, 0, False),
        (12, 12, 1, False),
        (12, 6, 11, False),
        (59.99, 59, 58, True),
        (60, 59, 58, False),
        (-1, -1, -1, False),
        (2, 2, 3, False),
    ],
)
def test_open_bounds(elapsed, clock, quote, passes):
    start = datetime(2026, 11, 23, 9, 30, tzinfo=m.ET)
    args = [
        {"entryTiming": t.OPEN},
        *(start + timedelta(seconds=i) for i in (elapsed, clock, quote)),
    ]
    if passes:
        t.check_open(*args)
    else:
        with pytest.raises(ValueError, match="REGULAR_OPEN"):
            t.check_open(*args)


@pytest.mark.parametrize("early,late", [("113.20", "114.50"), ("114.50", "113.20")])
def test_paired_window_changes_plan_not_close_ranking(early, late):
    b = batch()
    book = m.OpeningBook(
        startingEquity="25000",
        equity="25000",
        priorCloseEquity="25000",
        peakEquity="25000",
        drawdownLatched=False,
        availableSettledCash="25000",
        openStopRisk="0",
        occupiedAssets=(),
        sectorExposure={"ALL": "0"},
        sourceRef="fixture:book",
    )

    def decide(minute, ask):
        at = datetime(2026, 11, 23, 9, minute, tzinfo=m.ET)
        quotes = tuple(
            m.OpeningQuote(
                assetId=s.assetId,
                asOf=at,
                receivedAt=at,
                validUntil=at + timedelta(seconds=5),
                bid=m.D(ask) - m.D(".02"),
                ask=ask,
                tick=".01",
                sector="ALL",
                feeBound="1",
                sourceRef="fixture:paired",
            )
            for s in b.securities
        )
        return m.allocate(
            b,
            at,
            quotes,
            book,
            regime_confirmed=True,
            entry_policy={"entryTiming": t.OPEN} if minute == 30 else {},
        )

    a, z = decide(30, early), decide(45, late)
    assert a["sourceDigest"] == z["sourceDigest"] and a["openingDigest"] != z["openingDigest"]
    assert [x["signalId"] for x in a["decisions"]] == [x["signalId"] for x in z["decisions"]]
    assert [sum(r.get("units", 0) > 0 for r in out["decisions"]) for out in (a, z)] == (
        [2, 0] if early == "113.20" else [0, 2]
    )
