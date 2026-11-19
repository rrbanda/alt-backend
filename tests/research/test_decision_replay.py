import json
from decimal import Decimal
from pathlib import Path

import pytest

from app.research.decisions import Household, Trading, evaluate
from examples.decision_packets import household, trading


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


def test_temporal_integrity_and_distinct_binding_limits():
    for limited, units, reason in [(False, 49, "STOP_RISK"), (True, 20, "SECTOR")]:
        data = trading(limited)

        def result():
            return evaluate(Trading.model_validate(data))["result"]

        assert (result()["units"], result()["binding"]) == (units, [reason])
        assert result()["evidence"]["consensus"] == "1.00"
        data["book"]["at"] = "2026-05-06T13:31:00Z"
        assert result()["reasons"] == ["ENTRY_OR_BOOK_EXPIRED"]
        data["asOf"] = "2026-05-06T21:00:00Z"
        assert result()["outcome"] == "SETUP_ONLY" and "units" not in result()
        del data["consensus"][0]
        assert result()["reasons"] == ["EPS_VINTAGE_REQUIRED"]


def test_nautilus_parity_and_independent_gap_loss_ledger():
    pytest.importorskip("nautilus_trader")
    from app.research.nautilus_replay import Tick, run

    ticks = [
        Tick.model_validate(x) for x in json.loads(Path("examples/replay-quotes.json").read_text())
    ]
    p = Trading.model_validate(trading(p1=True))
    replay = run(p, ticks)
    assert replay == run(p, ticks)
    assert replay["decision"] == evaluate(p)
    assert [(f["side"], f["units"], f["price"]) for f in replay["fills"]] == [
        ("BUY", "41", "104.00"),
        ("SELL", "41", "97.50"),
    ]
    assert Decimal(replay["netRealizedUsd"]) == Decimal("-268.50")
    assert Decimal(replay["endingCashUsd"]) == Decimal("49731.50")
    assert replay["endingUnits"] == "0"
