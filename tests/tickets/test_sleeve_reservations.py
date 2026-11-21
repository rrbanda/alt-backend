from decimal import Decimal as D

import pytest

from app.services.sleeve_reservations import reservation_breakdown as book


def test_claim_partial_cancel_exit_and_rebuild_from_duplicate_callbacks():
    plan = dict(
        units=20, limit="100", stop="95", feeBoundUsd=".10", asset="test-asset", symbol="EX"
    )
    assert book(plan, None, [])["reservedCash"] == D("2000.10")
    parent = dict(
        id="native",
        asset_id="test-asset",
        symbol="EX",
        type="limit",
        side="buy",
        limit_price="100",
        filled_qty="5",
        qty="20",
        status="pending_cancel",
    )
    f = dict(
        id="one",
        symbol="EX",
        order_id="native",
        activity_type="FILL",
        side="buy",
        qty="5",
        price="99",
    )
    b = book(plan, parent, [f, f])
    assert (b["spentCash"], b["heldCost"], b["openRisk"], b["reservedRisk"], b["reservedCash"]) == (
        495,
        495,
        20,
        D("75.10"),
        D("1500.10"),
    )
    parent["status"] = "canceled"
    b = book(plan, parent, [f], sold_qty=3)
    assert (b["heldCost"], b["reservedQty"], b["ownedQty"], b["openRisk"], b["reservedCash"]) == (
        198,
        0,
        2,
        8,
        D(".10"),
    )
    for bad in ([f | {"order_id": "other"}], [f, f | {"price": "98"}], []):
        with pytest.raises(ValueError):
            book(plan, parent, bad)
    with pytest.raises(ValueError):
        book(plan, parent, [f], sold_qty=6)
