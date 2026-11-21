from decimal import Decimal

import pytest

from app.research.sec_shared_case import account, reserve


def test_competing_orders_consume_sector_before_any_fill():
    def row(s, t, cap, stop):
        return dict(
            symbol=s, accession=s, firstQuote={"t": f"2022-07-05T13:30:0{t}Z"}, limit=cap, stop=stop
        )

    mu = row("MU", 0, "54.72", "47.93")
    jbl = row("JBL", 1, "52.11", "46.97")
    orders = reserve([jbl, mu])
    assert orders["MU"]["requested"] == 7 and orders["JBL"]["requested"] == 2
    assert Decimal(orders["JBL"]["remainingSectorUsd"]) == Decimal("12.74")
    jbl["firstQuote"]["t"] = "2022-07-05T13:30:03Z"
    with pytest.raises(ValueError, match="Interleaved"):
        reserve([mu, jbl])


def test_partial_unknown_has_cash_but_no_portfolio_pnl():
    r = account(
        {"EBF": {"requested": 24}},
        {
            "EBF": {
                "state": "TAPE_COVERAGE_UNKNOWN",
                "simulatedFills": [["2022-07-05T13:30:03Z", "BUY", 3, "20.23", "1"]],
            }
        },
    )
    assert r["cashFromBookedFillsUsd"] == "9938.31" and r["lastEvidencedUnits"] == {"EBF": 3}
    assert r["tradePnlAfterFeesUsd"] is None
