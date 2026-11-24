from copy import deepcopy
from decimal import Decimal as D
from uuid import uuid4

import pytest

from app.services.spy_smoke import observation, prices


@pytest.mark.parametrize(
    "case,state",
    [
        ("unfilled", "UNFILLED"),
        ("protected", "PROTECTED"),
        ("race", "UNPROTECTED"),
        ("held_stop", "UNPROTECTED"),
        ("verified_held_stop", "PROTECTED"),
        ("canceled_direct_stop", "UNPROTECTED"),
        ("unlinked_stop", "UNPROTECTED"),
        ("other_direct_id", "UNPROTECTED"),
        ("terminal", "FLAT"),
    ],
)
def test_actual_ownership_and_open_pair_required(case, state):
    asset, cid = str(uuid4()), "spy-" + "a" * 40
    at = "2026-11-24T19:00:00+00:00"
    terms = dict(asset=asset, quoteAt=at, limit="700", stop="693", target="707", cash="2000")
    qty = "0" if case == "unfilled" else "1"
    common = dict(
        asset_id=asset,
        symbol="SPY",
        qty="1",
        filled_qty="0",
        time_in_force="gtc",
        extended_hours=False,
        side="sell",
        status="new",
    )
    legs = [
        common | dict(id=str(uuid4()), type="stop", stop_price="693"),
        common | dict(id=str(uuid4()), type="limit", limit_price="707"),
    ]
    parent = common | dict(
        id=str(uuid4()),
        client_order_id=cid,
        side="buy",
        order_class="bracket",
        type="limit",
        limit_price="700",
        filled_qty=qty,
        status="filled" if qty == "1" else "new",
        legs=legs,
    )
    activities = []

    def fill(order, price):
        activities.append(
            dict(
                id=str(uuid4()),
                order_id=order["id"],
                activity_type="FILL",
                price=price,
                qty="1",
                symbol="SPY",
                side=order["side"],
                transaction_time=at,
            )
        )

    if qty == "1":
        fill(parent, "700")
    if case == "terminal":
        legs[0]["status"] = "canceled"
        legs[1].update(status="filled", filled_qty="1")
        fill(legs[1], "707")
    elif case in ("unfilled", "race"):
        for leg in legs:
            leg["status"] = "held" if case == "unfilled" else "canceled"
    elif case in (
        "held_stop",
        "verified_held_stop",
        "canceled_direct_stop",
        "unlinked_stop",
        "other_direct_id",
    ):
        legs[0]["status"] = "held"
    held = case not in ("unfilled", "terminal")
    book = dict(
        orders=[deepcopy(r) for r in [parent, *legs] if r["status"] == "new"],
        positions=[dict(symbol="SPY", asset_id=asset, side="long", qty="1")] if held else [],
        activities=activities,
        bookedCash="1300" if held else "2007" if case == "terminal" else "2000",
    )
    direct = deepcopy(legs) if case != "held_stop" else []
    if case == "canceled_direct_stop":
        direct[0]["status"] = "canceled"
    if case == "unlinked_stop":
        direct[0]["parent_order_id"] = str(uuid4())
    if case == "other_direct_id":
        direct[0]["id"] = str(uuid4())
    got = observation(terms, cid, parent, book, direct)
    assert got["state"] == state and got["cashTied"]
    if case == "verified_held_stop":
        assert got["protectionBasis"] == "NATIVE_CONTINGENT_STOP"
    if case == "terminal":
        assert D(got["gross"]) == 7 and got["confirmedNet"] is None


def test_preview_never_exceeds_signed_budget():
    for ask in map(D, ["710.21", "999.99", "1000"]):
        limit, stop, target = prices(ask)
        assert stop < limit < target and ask <= limit <= min(D(1000), ask * D("1.002"))
    with pytest.raises(ValueError):
        prices(D("1000.01"))
