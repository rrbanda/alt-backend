from datetime import UTC, datetime
from decimal import Decimal as D

import pytest

from app.research.decisions import digest
from app.services.pilot_cost_ledger import loss_headroom, reconcile


def example():
    rows = [
        dict(
            id=side,
            order_id=side,
            side=side,
            qty="1",
            price=px,
            symbol="FIX",
            activity_type="FILL",
            transaction_time="2026-11-25T15:00:00Z",
        )
        for side, px in (("buy", "100"), ("sell", "105"))
    ]
    lot = dict(
        id="position",
        symbol="FIX",
        executions={
            r["id"]: digest([r["order_id"], r["qty"], r["price"], r["transaction_time"]])
            for r in rows
        },
        orders=["buy", "sell"],
        gross="5",
        bound=".06",
    )
    fee = dict(
        id="fee",
        order_id="sell",
        activity_type="FEE",
        currency="USD",
        status="executed",
        date="2026-11-27",
        net_amount="-.02",
    )
    base = dict(initialCash="1000", at="2026-11-24T10:00:00Z", externalAssets=["external"])
    snap = dict(
        native="fixture",
        at=datetime(2026, 11, 27, 16, tzinfo=UTC),
        reconciled=True,
        activities=rows + [fee],
        positions=[dict(asset_id="external", symbol="AMZN", side="long", qty="74")],
        bookedCash="1004.98",
        orders=[],
        openOrderIds=[],
    )
    return base, snap, lot


def test_posted_late_and_pending_are_not_double_counted_or_final():
    b, s, l = example()
    ledger = reconcile(b, s, [l])
    r = ledger["trades"]["position"]
    assert D(r["provisionalNetUsd"]) == D("4.92") and r["finalNetUsd"] is None
    assert loss_headroom(ledger, "2026-11-27") == D("-.08")
    final = reconcile(
        b,
        s,
        [l | {"final": dict(feeEvidenceRef="statement", feesUsd=".02", realizedNetUsd="4.98")}],
    )
    assert D(final["trades"]["position"]["finalNetUsd"]) == D("4.98")
    assert D(final["trades"]["position"]["reserveUsd"]) == 0


@pytest.mark.parametrize(
    "bad", ["foreign", "duplicate", "missing", "cash", "fee", "overrun", "symbol", "inventory"]
)
def test_flat_book_conflicts_never_create_cost_evidence(bad):
    b, s, l = example()
    rows = s["activities"]
    if bad == "foreign":
        rows[0]["order_id"] = "other"
    elif bad == "duplicate":
        rows.append(rows[-1])
    elif bad == "missing":
        rows.pop(0)
    elif bad == "cash":
        s["bookedCash"] = "1005"
    elif bad == "fee":
        rows[-1]["activity_type"] = "JNLC"
    elif bad == "overrun":
        rows[-1]["net_amount"] = "-.07"
        s["bookedCash"] = "1004.93"
    elif bad == "symbol":
        rows[-1]["symbol"] = "other"
    else:
        s["positions"][0]["qty"] = "75"
    with pytest.raises(ValueError):
        reconcile(b, s, [l])
