import pandas as pd

from app.research.sec_quarter_carry import asof


def test_later_exit_does_not_replenish_earlier_cohort_or_resolve_other_position():
    fills = [
        dict(
            at="2022-07-05T13:30:03Z",
            side="BUY",
            units=2,
            symbol="A",
            price="10",
            fee="1",
            cashAfterBookedFills="79",
        ),
        dict(
            at="2022-07-05T13:30:04Z",
            side="BUY",
            units=3,
            symbol="B",
            price="10",
            fee="1",
            cashAfterBookedFills="48",
        ),
        dict(
            at="2022-08-01T20:00:01Z",
            side="SESSION_20",
            units=3,
            symbol="B",
            price="11",
            fee="1",
            cashAfterBookedFills="80",
        ),
    ]
    case = dict(
        policy={"initialCashUsd": "100"},
        ledger={"fills": fills},
        legs={"A": {"gapAt": "2022-07-05T13:34:01Z"}, "B": {"state": "SIMULATED_AUCTION_EXIT"}},
    )
    assert asof(case, pd.Timestamp("2022-07-05T13:30:00Z"))["unknownLegs"] == []
    july = asof(case, pd.Timestamp("2022-07-08T13:30:00Z"))
    assert july["cashFromBookedFillsUsd"] == "48" and july["lastEvidencedUnits"] == {"A": 2, "B": 3}
    aug = asof(case, pd.Timestamp("2022-08-02T13:30:00Z"))
    assert aug["cashFromBookedFillsUsd"] == "80" and aug["lastEvidencedUnits"] == {"A": 2, "B": 0}
    assert july["unknownLegs"] == aug["unknownLegs"] == ["A"]
    assert aug["availableForNewOrdersUsd"] is None
