"""BT3: reconstruct one entry commitment from its immutable plan and identified fills.

All values are USD, whole shares, and before separately reconciled fees. Outstanding
fee capacity is conservative; no sale proceeds or outside account balances enter here.
"""

from decimal import Decimal as D
from decimal import localcontext


def amount(x):
    a = D(str(x))
    if not a.is_finite() or a < 0:
        raise ValueError("INVALID_SLEEVE_AMOUNT")
    return a


def shares(x):
    a = amount(x)
    if a != a.to_integral_value():
        raise ValueError("UNSUPPORTED_SLEEVE_QUANTITY")
    return a


def reservation_breakdown(plan, parent, entry_fills, *, sold_qty=0):
    """Calling ledger has to bind the broker parent ID to the durable client claim,
    corroborate exits and current holdings, and verify working protection separately.
    A partially filled pending-cancel parent continues to reserve the full remainder.
    """
    with localcontext() as ctx:
        ctx.prec = 60
        n = shares(plan["units"])
        limit = amount(plan["limit"])
        stop = amount(plan["stop"])
        fee = amount(plan["feeBoundUsd"])
        sold = shares(sold_qty)
        if n <= 0 or not 0 < stop < limit or limit * n > 5000 or (limit - stop) * n + fee > 125:
            raise ValueError("ENTRY_PLAN_EXCEEDS_SLEEVE_LIMIT")
        seen = {}
        bought = spent = D(0)
        for f in entry_fills:
            if (
                not f["id"]
                or not parent
                or f["activity_type"] != "FILL"
                or f["order_id"] != parent["id"]
                or f["symbol"] != plan["symbol"]
                or f["side"] != "buy"
            ):
                raise ValueError("UNATTRIBUTED_SLEEVE_FILL")
            if f["id"] in seen:
                if seen[f["id"]] != f:
                    raise ValueError("CONFLICTING_SLEEVE_FILL")
                continue
            q = shares(f["qty"])
            px = amount(f["price"])
            if q <= 0 or not 0 < px <= limit:
                raise ValueError("INVALID_ENTRY_EXECUTION")
            seen[f["id"]] = f
            bought += q
            spent += q * px
        if sold > bought or bought > n:
            raise ValueError("SLEEVE_INVENTORY_MISMATCH")
        pending = n - bought
        if parent is not None:
            if (
                not parent.get("id")
                or parent["asset_id"] != plan["asset"]
                or parent["symbol"] != plan["symbol"]
                or parent["side"] != "buy"
                or parent["type"] != "limit"
                or D(parent["limit_price"]) != limit
                or shares(parent["qty"]) != n
                or shares(parent["filled_qty"]) != bought
            ):
                raise ValueError("SLEEVE_PARENT_MISMATCH")
            status = parent["status"]
            if (
                status == "filled"
                and bought != n
                or status == "new"
                and bought
                or status == "rejected"
                and bought
            ):
                raise ValueError("CONTRADICTORY_PARENT_STATE")
            if status in {"filled", "canceled", "expired", "rejected"}:
                pending = D(0)
            elif status not in {
                "new",
                "accepted",
                "partially_filled",
                "pending_cancel",
                "pending_new",
            }:
                raise ValueError("SLEEVE_PARENT_UNRESOLVED")
            elif status == "partially_filled" and not 0 < bought < n:
                raise ValueError("CONTRADICTORY_PARENT_STATE")
        avg = spent / bought if bought else D(0)
        owned = bought - sold
        # Fee held once for any live or filled trade until final costs supersede this calculation.
        fee_hold = fee if pending or bought else D(0)
        return dict(
            heldCost=owned * avg,
            reservedCash=pending * limit + fee_hold,
            reservedRisk=pending * (limit - stop) + fee_hold,
            openRisk=owned * max(D(0), avg - stop),
            ownedQty=owned,
            spentCash=spent,
            reservedQty=pending,
            averageCost=avg,
        )
