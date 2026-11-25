from copy import deepcopy
from decimal import Decimal as D

import pytest

from app.services.pilot_cost_ledger import reconcile
from app.services.protected_commissioning import bracket, capacity
from tests.tickets.test_spy_target_reprice import case  # noqa: F401


@pytest.mark.parametrize("change", ["mark", "fill", "ranked_cap", "aapl", "excluded"])
def test_recheck_after_allocation(change):
    from app.services.protected_commissioning import guard_handoff

    pin = {"version": "fixture"}
    plan = dict(
        legacyCommissioning=pin,
        symbol="FIX",
        legacyStateRef="protected",
        limit="100",
        stop="92.58",
        feeBoundUsd=".01",
        historicalReservation={"plannedRiskHoldUsd": "16.68"},
    )
    snap = dict(legacyStateRef="protected", legacyCharge="9.01", rankedRoom="7.43")
    guard_handoff(pin, plan, snap)
    if change == "mark":
        snap.update(legacyCharge="9.02", rankedRoom="7.42")
    elif change == "fill":
        snap["legacyStateRef"] = "sold"
    elif change == "ranked_cap":
        plan["stop"] = "89"
    elif change == "excluded":
        plan["symbol"] = "SPY"
    else:
        plan["historicalReservation"]["plannedRiskHoldUsd"] = "16.69"
    with pytest.raises(ValueError):
        guard_handoff(pin, plan, snap)


@pytest.mark.parametrize(
    "mark,ranked,other,charge,room",
    [
        ("716.21", "0", "0", "6.44", "10.00"),
        ("718.78", "0", "0", "9.01", "7.43"),
        ("718.78", "1", "2", "9.01", "4.43"),
        ("700", "0", "0", "6.44", "10"),
        ("730", "0", "0", "20.23", "0"),
        ("718.781", "0", "0", "9.02", "7.42"),
    ],
)
def test_separate_allowance_and_ranked_cap(mark, ranked, other, charge, room):
    assert capacity("716.21", "709.83", mark, 1, ranked=ranked, other=other) == (D(charge), D(room))


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "cash",
        "missing_stop",
        "unidentified",
        "foreign_fill",
        "no_mark",
        "short",
        "wrong_stop",
    ],
)
def test_partition_blocks_unknown_book_and_protection(case, bad):  # noqa: F811
    a, w, q, c, terms, parent, book = case
    pin = a | dict(
        id=a["smoke"],
        client=parent["client_order_id"],
        originalLimit=terms["limit"],
        stopPrice=terms["stop"],
        targetPrice=terms["target"],
        fillPrice="100",
        bound=".06",
        buyExecutions=w["observation"]["executions"],
    )
    book["positions"][0].update(market_value="101", current_price="101")
    book["positions"].append(dict(asset_id="external", symbol="AMZN", side="long", qty="74"))
    book.update(
        openOrderIds=[a["target"]], at=__import__("datetime").datetime.fromisoformat(w["end"])
    )
    direct = deepcopy(parent["legs"])
    if bad == "cash":
        book["bookedCash"] = "4901"
    if bad == "missing_stop":
        direct.pop()
    if bad == "unidentified":
        book["positions"].append(dict(asset_id="x", symbol="X", qty="1", side="long"))
    if bad == "foreign_fill":
        book["activities"].append(book["activities"][0] | dict(id="other", order_id="unknown"))
    if bad == "no_mark":
        book["positions"][0]["current_price"] = "0"
    if bad == "short":
        book["positions"][0]["side"] = "short"
    if bad == "wrong_stop":
        direct[1]["stop_price"] = "10"

    def evaluate():
        l = bracket(pin, parent, direct, book, commissioning=True)
        return reconcile(
            dict(initialCash="5000", at=a["validFrom"], externalAssets=["external"]),
            book,
            [l],
            partitioned=True,
        )

    if bad:
        with pytest.raises(ValueError):
            evaluate()
    else:
        result = evaluate()
        assert result["cashUsd"] == "4900"
        assert result["trades"][a["smoke"]]["unrealizedUsd"] == "1"
        assert result["trades"][a["smoke"]]["grossUsd"] == "0"
