from uuid import uuid4

import pytest

from app.services.mechanical_history import aggregate
from app.services.validation_exit_recovery import action
from tests.tickets.test_mechanical_history import case


@pytest.mark.parametrize(
    "fault", [None, "other_ticket", "wrong_floor", "foreign_child", "late_sell"]
)
def test_original_and_successor_replay_exact_claims_and_oco(fault):
    trials, parents, s, now = case()
    old, new = trials
    b = trials[new]["order"]
    b["tick"] = "0.01"
    legs = parents[new]["legs"]
    for leg in legs:
        leg["status"] = "canceled"
    claims = {
        k: action(new, k, [r["id"] for r in legs]) for k in ("CANCEL_PAIR", "IOC", "RECOVERY_OCO")
    }
    claims["IOC"]["floor"] = "341.99"
    ioc = legs[0] | dict(
        id=str(uuid4()),
        order_class="simple",
        limit_price="341.99",
        status="expired",
        time_in_force="ioc",
        client_order_id=claims["IOC"]["client"],
    )
    stop = legs[1] | dict(id=str(uuid4()), status="new")
    oco = legs[0] | dict(
        id=str(uuid4()),
        status="new",
        order_class="oco",
        legs=[stop],
        client_order_id=claims["RECOVERY_OCO"]["client"],
    )
    stop["parent_order_id"] = oco["id"]
    s["orders"] = [*parents[old]["legs"], oco, stop]
    exits = {new: dict(claims=claims, found=dict(IOC=ioc, RECOVERY_OCO=oco))}
    if fault == "other_ticket":
        ioc["client_order_id"] = action(old, "IOC", [r["id"] for r in legs])["client"]
    elif fault == "wrong_floor":
        ioc["limit_price"] = "338"
    elif fault == "foreign_child":
        stop["parent_order_id"] = parents[old]["id"]
    elif fault == "late_sell":
        # Both the supposedly canceled target and the later recovery filled.
        # The account's other ticket still owns its share; net-zero account
        # inventory does not authorize treating that share as sold.
        for row in (legs[0], oco):
            row.update(status="filled", filled_qty="1")
            s["activities"].append(
                s["activities"][0]
                | dict(id=str(uuid4()), side="sell", price=b["target"], order_id=row["id"])
            )
        s["positions"] = []
        s["orders"] = parents[old]["legs"]
    s["openOrderIds"] = [r["id"] for r in s["orders"]]

    def check():
        return aggregate(trials, parents, s, now, exits=exits)

    if fault:
        with pytest.raises(ValueError):
            check()
        return
    result = check()
    assert result["orders"][oco["id"]] == [new, "ocoTarget"]
    assert result["orders"][stop["id"]] == [new, "ocoStop"]
    assert result["lots"][old]["covered"] == "1"
    # Unreleased canceled originals and expired IOC are still possible sells.
    assert result["lots"][new]["covered"] == "0" and result["lots"][new]["sellHold"] == "3"
    assert "EXCESS_SELL_RESERVATION" in result["blockers"]


def test_ioc_fill_only_reduces_its_own_lot():
    trials, parents, s, now = case()
    old, new = trials
    trials[new]["order"]["tick"] = "0.01"
    legs = parents[new]["legs"]
    for row in legs:
        row["status"] = "canceled"
    claims = {k: action(new, k, [r["id"] for r in legs]) for k in ("CANCEL_PAIR", "IOC")}
    claims["IOC"]["floor"] = "341"
    ioc = legs[0] | dict(
        id=str(uuid4()),
        client_order_id=claims["IOC"]["client"],
        order_class="simple",
        type="limit",
        limit_price="341",
        time_in_force="ioc",
        status="filled",
        filled_qty="1",
    )
    s["activities"].append(
        s["activities"][1] | dict(id="sale", order_id=ioc["id"], side="sell", price="342")
    )
    s["positions"][0]["qty"] = "1"
    s["orders"] = parents[old]["legs"]
    s["openOrderIds"] = [r["id"] for r in s["orders"]]
    r = aggregate(trials, parents, s, now, exits={new: dict(claims=claims, found=dict(IOC=ioc))})
    assert (r["lots"][old]["owned"], r["lots"][new]["owned"]) == ("1", "0")
    assert r["executions"]["sale"][0] == new
