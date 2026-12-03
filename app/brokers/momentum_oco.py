"""ALT-MOM-01 Alpaca Paper OCO wire contract per independently confirmed buy execution."""

from decimal import Decimal as D
from uuid import UUID

from app.research.decisions import digest


def sell_pair(*, account, leg, execution, asset, symbol, units, stop, target, tick):
    if (
        not all([account, leg, execution, asset, symbol])
        or type(units) is not int
        or units < 1
        or not all(p.is_finite() for p in (stop, target, tick))
        or not 0 < tick <= stop < target
        or stop % tick
        or target % tick
    ):
        raise ValueError("INVALID_MOMENTUM_OCO")
    return dict(
        symbol=symbol,
        qty=str(units),
        side="sell",
        type="limit",
        time_in_force="gtc",
        order_class="oco",
        extended_hours=False,
        take_profit=dict(limit_price=format(target, "f")),
        stop_loss=dict(stop_price=format(stop, "f")),
        client_order_id="mom-oco-" + digest([account, leg, execution])[:39],
    )


def working_pair(wire, asset, nested, execution_qty, owned_qty):
    """Require fresh nested order lookup AND independent whole-share ownership.
    A pending, elected, or partially executed leg needs reconciliation, not a
    redundant protection order. Native TP is reported as the top-level order.
    """
    if (
        type(execution_qty) is not int
        or type(owned_qty) is not int
        or owned_qty < execution_qty
        or execution_qty != int(wire["qty"])
        or nested["order_class"] != "oco"
        or nested["client_order_id"] != wire["client_order_id"]
        or nested["type"] != "limit"
        or D(nested["limit_price"]) != D(wire["take_profit"]["limit_price"])
        or len(nested["legs"]) != 1
    ):
        raise ValueError("OCO_NOT_CORROBORATED")
    child = nested["legs"][0]
    if (
        child["type"] != "stop"
        or child.get("limit_price") is not None
        or D(child["stop_price"]) != D(wire["stop_loss"]["stop_price"])
    ):
        raise ValueError("STOP_FORM_MISMATCH")
    ids = []
    for row in (nested, child):
        if (
            row["status"] != "new"
            or row["side"] != "sell"
            or row["time_in_force"] != "gtc"
            or row["asset_id"] != asset
            or row["symbol"] != wire["symbol"]
            or row.get("extended_hours") is not False
            or D(row["qty"]) != execution_qty
            or D(row["filled_qty"]) != 0
        ):
            raise ValueError("OCO_LEG_NOT_WORKING")
        ids.append(str(UUID(row["id"])))
    if ids[0] == ids[1]:
        raise ValueError("OCO_ID_CONFLICT")
    return dict(targetId=ids[0], stopId=ids[1], confirmedProtectedQty=execution_qty)


class AlpacaPaperOco:
    """Fixed Paper origin. Only used with a committed protection claim."""

    async def send(self, wire, account, prewrite):
        import httpx

        from app.brokers import alpaca_paper as paper
        from app.brokers import postfill
        from app.config import settings

        postfill.enabled()
        if (
            wire.get("order_class") != "oco"
            or wire.get("side") != "sell"
            or wire.get("type") != "limit"
            or wire.get("time_in_force") != "gtc"
            or wire.get("extended_hours") is not False
            or not wire.get("client_order_id", "").startswith("mom-oco-")
            or set(wire.get("stop_loss", {})) != {"stop_price"}
            or set(wire.get("take_profit", {})) != {"limit_price"}
        ):
            raise ValueError("INVALID_MOMENTUM_OCO")
        await paper.identity(account)
        async with httpx.AsyncClient(
            trust_env=False, follow_redirects=False, timeout=settings.ALPACA_READ_TIMEOUT_SECONDS
        ) as client:
            await prewrite()
            response = await client.post(
                paper.PAPER + "/v2/orders",
                json=wire,
                headers={
                    "APCA-API-KEY-ID": settings.ALPACA_KEY_ID,
                    "APCA-API-SECRET-KEY": settings.ALPACA_SECRET_KEY,
                },
            )
            response.raise_for_status()

    async def lookup(self, client_id, account):
        from app.brokers import alpaca_paper as paper

        await paper.identity(account)
        head = await paper.read("/orders:by_client_order_id", {"client_order_id": client_id})
        if head["client_order_id"] != client_id:
            raise ValueError("OCO_LOOKUP_CONFLICT")
        ref = str(UUID(head["id"]))
        nested = await paper.read("/orders/" + ref, {"nested": "true"})
        if nested["id"] != ref or nested["client_order_id"] != client_id:
            raise ValueError("OCO_NATIVE_ID_CHANGED")
        return nested


def reconcile_book(*, parent, activities, owned, groups, open_sell_ids, asset, capability):
    """Compare cumulative native order quantities to independent FILL activity.

    groups is the durable assignment of original buy execution IDs to each
    committed wire and nested broker lookup. No sell acknowledgement alone
    changes owned shares. Unrecognized broker resize semantics fail closed.
    """
    from app.services.fill_evidence import observed_fills

    if (
        capability not in {"PER_FILL", "AGGREGATE"}
        or type(owned) is not int
        or owned < 0
        or parent.get("asset_id") != asset
        or parent.get("side") != "buy"
    ):
        raise ValueError("MOM_OWNERSHIP_UNKNOWN")
    total, _, refs, gap = observed_fills(parent, activities)
    if gap:
        raise ValueError("MOM_PARENT_FILL_UNKNOWN")

    def whole(value):
        n = D(value)
        if not n.is_finite() or n < 0 or n != int(n):
            raise ValueError("MOM_UNSUPPORTED_QUANTITY")
        return int(n)

    buys = {
        row["id"]: whole(row["qty"]) for row in activities if row.get("order_id") == parent["id"]
    }
    assigned = set()
    ids = set()
    working = set()
    covered = sold = 0
    if capability == "AGGREGATE" and len(groups) > 1:
        raise ValueError("MOM_COMPETING_GROUPS")
    for executions, wire, row in groups:
        part = set(executions)
        if (
            not part
            or not part <= set(refs)
            or part & assigned
            or len(part) != len(executions)
            or (capability == "PER_FILL" and len(part) != 1)
        ):
            raise ValueError("MOM_FILL_ASSIGNMENT_CONFLICT")
        assigned.update(part)
        n = sum(buys[k] for k in part)
        if (
            whole(wire["qty"]) != n
            or row["client_order_id"] != wire["client_order_id"]
            or row["order_class"] != "oco"
            or row["type"] != "limit"
            or D(row["limit_price"]) != D(wire["take_profit"]["limit_price"])
            or len(row["legs"]) != 1
        ):
            raise ValueError("MOM_TARGET_BINDING_CHANGED")
        child = row["legs"][0]
        if (
            child["type"] != "stop"
            or child.get("limit_price") is not None
            or D(child["stop_price"]) != D(wire["stop_loss"]["stop_price"])
        ):
            raise ValueError("MOM_STOP_BINDING_CHANGED")
        remaining = []
        group_sold = 0
        for leg in (row, child):
            ref = str(UUID(leg["id"]))
            if (
                ref in ids
                or leg["asset_id"] != asset
                or leg["symbol"] != parent["symbol"]
                or leg["side"] != "sell"
                or leg["time_in_force"] != "gtc"
                or leg.get("extended_hours") is not False
            ):
                raise ValueError("MOM_EXIT_BINDING_UNKNOWN")
            ids.add(ref)
            done = whole(leg["filled_qty"])
            qty = whole(leg["qty"])
            status = leg["status"]
            if (
                qty > n
                or done > qty
                or (status == "filled" and done != qty)
                or (status == "new" and done)
            ):
                raise ValueError("MOM_EXIT_QUANTITY_CONFLICT")
            if done or any(f.get("order_id") == ref for f in activities):
                checked, _, _, gap = observed_fills(leg, activities)
                if gap or whole(checked) != done:
                    raise ValueError("MOM_EXIT_FILL_UNKNOWN")
            group_sold += done
            if status in {"new", "partially_filled"}:
                working.add(ref)
                remaining.append(qty - done)
            elif status not in {"filled", "canceled", "expired", "rejected"}:
                raise ValueError("MOM_EXIT_STATE_UNKNOWN")
        left = n - group_sold
        if left < 0 or any(r != left for r in remaining):
            raise ValueError("MOM_EXIT_OVERSELL_CONFLICT")
        sold += group_sold
        if len(remaining) == 2:
            covered += left
    if working != set(open_sell_ids) or whole(total) - sold != owned:
        raise ValueError("MOM_EXTERNAL_OR_UNRECONCILED_POSITION")
    return dict(
        bought=whole(total),
        sold=sold,
        owned=owned,
        protected=covered,
        unprotected=owned - covered,
        unassignedExecutions=sorted(set(refs) - assigned),
        workingSells=sorted(working),
        status="FLAT"
        if not owned and not working and parent["status"] in {"filled", "canceled", "expired"}
        else "PROTECTED"
        if owned and covered == owned
        else "RECONCILE",
    )
