"""AR-003: compare an observed order with its independent execution activities."""

from decimal import Decimal, localcontext

from fastapi import HTTPException

from app.brokers import alpaca_paper as paper


def stop_coverage(parent, positions, ticket, verified_units):
    """Assess one attached sell stop against an independently observed long position."""
    if verified_units is None or Decimal(verified_units) <= 0:
        return "UNCONFIRMED", "OWNED_UNITS_UNCONFIRMED"
    owned = [
        p for p in positions if isinstance(p, dict) and p.get("asset_id") == ticket.instrument_id
    ]
    children = parent.get("legs")
    # Accept both OTO (legacy) and bracket (current) order classes.
    # Bracket gives DAY entry + GTC stop natively; OTO required matching TIF.
    if (
        len(owned) != 1
        or owned[0].get("side") != "long"
        or parent.get("order_class") not in {"oto", "bracket"}
        or not isinstance(children, list)
        or len(children) != 1
        or not isinstance(children[0], dict)
    ):
        return "UNCONFIRMED", "PARENT_CHILD_OR_OWNERSHIP_UNCONFIRMED"
    stop = children[0]
    if (
        not stop.get("id")
        or stop.get("id") == parent["id"]
        or stop.get("asset_id") != ticket.instrument_id
        or stop.get("type") != "stop"
        or stop.get("side") != "sell"
        or stop.get("status") != "new"
        or str(stop.get("time_in_force")).upper() != ticket.stop_tif
        or ticket.stop_tif != "GTC"
        or stop.get("extended_hours") is not False
    ):
        return "UNCONFIRMED", "STOP_TERMS_OR_STATUS_UNCONFIRMED"
    try:
        price = Decimal(paper.amount(stop.get("stop_price")))
        qty = Decimal(paper.amount(stop.get("qty")))
        done = Decimal(paper.amount(stop.get("filled_qty")))
        position = Decimal(paper.amount(owned[0].get("qty")))
    except HTTPException:
        return "UNCONFIRMED", "STOP_OR_POSITION_OBSERVATION_INVALID"
    if (
        done
        or price != ticket.stop_price
        or position != Decimal(verified_units)
        or not 0 < qty <= position
    ):
        return "UNCONFIRMED", "POSITION_OR_STOP_MISMATCH"
    # Position may include external round trips or other desk legs. Matching the balance
    # alone cannot establish strategy ownership, even with a correctly linked stop.
    if qty < position:
        return "PARTIAL", "OBSERVED_STOP_QUANTITY_SHORTFALL"
    return "UNCONFIRMED", "LINKED_STOP_PRESENT_OWNERSHIP_HISTORY_REQUIRED"


def observed_fills(order, activities):
    """Return corroborated quantity and weighted price, or an explicit evidence gap.

    Absence in a bounded activity page cannot confirm zero executions.
    """
    records = {}
    for row in activities:
        if not isinstance(row, dict):
            return None, None, [], "MALFORMED_ACTIVITY"
        if row.get("order_id") != order["id"]:
            continue
        ref = row.get("id")
        if (
            not isinstance(ref, str)
            or not ref
            or row.get("activity_type") != "FILL"
            or row.get("side") != order.get("side")
            or row.get("symbol") != order.get("symbol")
        ):
            return None, None, [], "FILL_BINDING_MISMATCH"
        try:
            fill = (
                Decimal(paper.amount(row.get("qty"))),
                Decimal(paper.amount(row.get("price"))),
                paper.stamp(row.get("transaction_time")),
            )
        except HTTPException:
            return None, None, [], "MALFORMED_FILL"
        if min(fill[:2]) <= 0 or records.setdefault(ref, fill) != fill:
            return None, None, [], "CONFLICTING_EXECUTION"
    with localcontext() as ctx:
        ctx.prec = 90
        total = sum((qty for qty, _, _ in records.values()), Decimal(0))
        if not records or total != Decimal(paper.amount(order.get("filled_qty"))):
            return None, None, [], "FILL_ACTIVITIES_INCOMPLETE"
        average = sum(qty * price for qty, price, _ in records.values()) / total
        return (
            format(total, "f"),
            format(average.quantize(Decimal("1e-18")), "f"),
            sorted(records),
            None,
        )
