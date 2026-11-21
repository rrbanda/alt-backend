import json
from decimal import Decimal
from pathlib import Path

import pytest

from app.research.decisions import Household, evaluate
from examples.decision_packets import household


def test_wealth_exact_target_and_evidence_failures():
    data = household()
    result = evaluate(Household.model_validate(data))["result"]
    assert [Decimal(x["exchangeUsd"]) for x in result["legs"]] == [
        Decimal("6838.30"),
        Decimal("82171.25"),
    ]
    assert result["afterUsd"] == {"EQUITY": "321866.3", "BOND": "114952.25", "CASH": "22990.45"}
    assert result["fundingCashAfterUsd"] == "5990.45" and result["taxableSalesUsd"] == "0"
    for fields, reason in [
        ({"reservedCash": "90000"}, "INSUFFICIENT_IRA_CASH"),
        ({"menu": {"EQUITY": "E"}}, "NO_FEASIBLE_CASH_ONLY_ROUTE"),
    ]:
        assert evaluate(Household.model_validate(data | fields))["result"]["reasons"] == [reason]
    data["balances"][3]["asset"] = "UNKNOWN"
    assert evaluate(Household.model_validate(data))["result"]["reasons"] == ["UNCLASSIFIED_HOLDING"]
