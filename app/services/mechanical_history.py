"""BT1/BT3: offline attribution of account evidence, never an order command."""

from datetime import timedelta
from decimal import Decimal as D
from decimal import localcontext
from uuid import UUID

from app.brokers.alpaca_paper import amount, stamp
from app.research.decisions import digest
from app.services.fill_evidence import observed_fills


def execution_book(orders, activities):
    """Tie every order's cumulative quantity to unique, side-bound execution IDs."""
    totals = {"buy": D(0), "sell": D(0)}
    receipts = {}
    gross = D(0)
    ids = {r["id"] for r in orders}
    if len(ids) != len(orders):
        raise ValueError("DUPLICATE_NATIVE_ID")
    selected = {}
    for f in activities:
        if f.get("activity_type") != "FILL" or f.get("order_id") not in ids:
            continue
        if not f.get("id") or selected.setdefault(f["id"], f) != f:
            raise ValueError("CONFLICTING_EXECUTION_ID")
    with localcontext() as ctx:
        ctx.prec = 90
        for order in orders:
            fills = [f for f in selected.values() if f["order_id"] == order["id"]]
            if not fills and D(amount(order["filled_qty"])) == 0:
                continue
            if observed_fills(order, fills)[-1]:
                raise ValueError("FILL_HISTORY_INCOMPLETE")
            for f in fills:
                n = D(f["qty"])
                totals[f["side"]] += n
                gross += n * D(f["price"]) * (1 if f["side"] == "sell" else -1)
                receipts[f["id"]] = digest(
                    [order["id"], f["qty"], f["price"], f["transaction_time"]]
                )
    return totals["buy"], totals["sell"], gross, receipts


def _bracket(parent, order, client):
    legs = parent.get("legs") or []
    if (
        parent["client_order_id"] != client
        or parent["side"] != "buy"
        or parent["type"] != "limit"
        or parent["order_class"] != "bracket"
        or D(parent["limit_price"]) != D(order["limit"])
    ):
        raise ValueError("TRIAL_PARENT_CHANGED")
    result = {"entry": parent}
    for leg in legs:
        role = leg["type"]
        if (
            role not in {"limit", "stop"}
            or role in result
            or leg["side"] != "sell"
            or leg.get("legs")
            or leg.get("parent_order_id", parent["id"]) != parent["id"]
            or role == "limit"
            and D(leg["limit_price"]) != D(order["target"])
            or role == "stop"
            and (leg.get("limit_price") is not None or D(leg["stop_price"]) != D(order["stop"]))
        ):
            raise ValueError("TRIAL_BRACKET_CHANGED")
        result[role] = leg
    for row in result.values():
        if (
            str(UUID(row["id"])) != row["id"]
            or row["asset_id"] != order["asset"]
            or row["symbol"] != "AAPL"
            or row["extended_hours"] is not False
            or row["time_in_force"] != "gtc"
            or not 0 < D(amount(row["qty"])) <= 1
            or D(amount(row["filled_qty"])) > D(row["qty"])
        ):
            raise ValueError("TRIAL_NATIVE_TERMS_CHANGED")
    if D(parent["qty"]) != 1:
        raise ValueError("TRIAL_PARENT_CHANGED")
    return result


def aggregate(trials, parents, snap, now, *, unknown_sells=frozenset(), exits=None):
    """Replay one original and one prospective successor. Missing parents reserve one each.

    Inputs are trusted adapter observations, not caller attestations of authority.
    The returned reservations are conservative bounds, not available capacity.
    """
    with localcontext(prec=90):
        return _aggregate(trials, parents, snap, now, unknown_sells, exits or {})


def _aggregate(trials, parents, snap, now, unknown_sells, exits):
    holds = unknown_sells if isinstance(unknown_sells, dict) else dict.fromkeys(unknown_sells, 1)
    if (
        len(trials) != 2
        or set(parents) != set(trials)
        or holds.keys() - trials.keys()
        or any(type(n) is not int or n <= 0 for n in holds.values())
        or exits.keys() - trials.keys()
    ):
        raise ValueError("TRIAL_SET_CHANGED")
    if not (
        snap["reconciled"] is True
        and now - timedelta(seconds=5) <= snap["start"] <= snap["at"] <= now
    ):
        raise ValueError("TRIAL_BOOK_STALE")
    assets = {t["order"]["asset"] for t in trials.values()}
    if len(assets) != 1:
        raise ValueError("TRIAL_ASSET_CHANGED")
    asset = assets.pop()
    ids, executions, lots, blockers = {}, {}, {}, set()
    open_orders = {r["id"]: r for r in snap["orders"]}
    if len(open_orders) != len(snap["orders"]) or sorted(open_orders) != sorted(
        snap["openOrderIds"]
    ):
        raise ValueError("TRIAL_OPEN_BOOK_CONFLICT")
    for ticket, t in trials.items():
        order, parent = t["order"], parents[ticket]
        limit, stop, target, fee = (
            D(amount(order[k])) for k in ("limit", "stop", "target", "feeBound")
        )
        if (
            order["symbol"] != "AAPL"
            or order["kind"] != "MECHANICAL"
            or order["qty"] != 1
            or t["native"] != snap["native"]
            or not 0 < stop < limit < target
            or limit > 5000
            or limit - stop + fee > 125
        ):
            raise ValueError("TRIAL_PLAN_CHANGED")
        group = {} if parent is None else _bracket(parent, order, t["client"])
        if ticket in exits and parent is None:
            if any(r is not None for r in exits[ticket]["found"].values()):
                raise ValueError("EXIT_WITHOUT_ATTRIBUTED_PARENT")
            blockers.add("EXIT_PARENT_UNRESOLVED")
        elif ticket in exits:
            group.update(exit_lineage(ticket, order, group, exits[ticket]))
        for role, r in group.items():
            oid = r["id"]
            if oid in ids:
                raise ValueError("TRIAL_NATIVE_ID_REUSED")
            ids[oid] = [ticket, role]
            if (
                oid in open_orders
                and any(
                    open_orders[oid].get(k) != r[k]
                    for k in (
                        "side",
                        "asset_id",
                        "symbol",
                        "qty",
                        "filled_qty",
                        "status",
                        "type",
                        "time_in_force",
                        "extended_hours",
                    )
                )
                or oid in open_orders
                and any(
                    open_orders[oid].get(k) != r.get(k)
                    for k in ("limit_price", "stop_price", "client_order_id")
                )
            ):
                raise ValueError("TRIAL_OPEN_BOOK_CONFLICT")
        buy, sell, cash_flow, fills = execution_book(list(group.values()), snap["activities"])
        if executions.keys() & fills.keys() or not 0 <= sell <= buy <= 1:
            raise ValueError("TRIAL_FILL_CONFLICT")
        executions.update({k: [ticket, v] for k, v in fills.items()})
        owned = buy - sell
        leaves = 1 - buy  # No cancellation/404 releases an ambiguous late-buy reservation.
        legs = [group[k] for k in ("limit", "stop") if k in group]
        live_pair = legs
        if "ocoTarget" in group:
            live_pair = [group["ocoTarget"], group["ocoStop"]]
        covered = (
            owned > 0
            and len(live_pair) == 2
            and parent["status"] == "filled"
            and buy == 1
            and all(
                r["status"] == "new"
                and D(r["filled_qty"]) == 0
                and r["id"] in open_orders
                and D(r["qty"]) - D(r["filled_qty"]) == owned
                for r in live_pair
            )
        )
        if owned and not covered:
            blockers.add("PROTECTION_GAP")
        # Sibling alternatives reserve their maximum leaves, not their sum. An
        # independent, unidentified sell may execute in addition to either sibling.
        # Release the alternative sibling only after the *entire* bought
        # share was sold, both cumulative quantities are activity-backed,
        # and every member of the original bracket is terminal and absent
        # from the independently fetched open book. Cancel alone never does it.
        closed = (
            buy == sell == 1
            and {"entry", "limit", "stop"} <= group.keys()
            and parent["status"] == "filled"
            and all(
                r["id"] not in open_orders
                and r["status"] in {"filled", "canceled", "rejected", "expired"}
                for r in group.values()
            )
            and ticket not in unknown_sells
        )
        sell_hold = max(
            (
                D(r["qty"]) - D(r["filled_qty"])
                for r in legs
                if not closed and r["status"] not in {"filled", "rejected"}
            ),
            default=D(0),
        ) + holds.get(ticket, 0)
        if not closed and "ioc" in group:
            sell_hold += D(group["ioc"]["qty"]) - D(group["ioc"]["filled_qty"])
        if not closed and "ocoTarget" in group:
            sell_hold += max(D(r["qty"]) - D(r["filled_qty"]) for r in live_pair)
        if ticket in unknown_sells:
            blockers.add("UNKNOWN_SELL")
            if covered:
                covered = False
                blockers.add("PROTECTION_GAP")
        if sell_hold > leaves + owned:
            blockers.add("EXCESS_SELL_RESERVATION")
            if covered:
                covered = False
                blockers.add("PROTECTION_GAP")
        if parent is not None:
            blockers.add("PARENT_OBSERVED")
        if fills:
            blockers.add("EXECUTION_OBSERVED")
        lots[ticket] = dict(
            owned=str(owned),
            covered=str(owned if covered else 0),
            terminalFlat=closed,
            fillCashFlowUsd=str(cash_flow),
            realizedGrossUsd=str(cash_flow) if closed else None,
            buyHold=str(leaves),
            sellHold=str(sell_hold),
            cashHold=str(leaves * limit + fee),
            notionalHold=str((leaves + owned) * limit),
            riskHold=str((leaves + owned) * (limit - stop) + fee),
            slots=int(leaves + owned > 0),
        )
    if open_orders.keys() - ids.keys():
        raise ValueError("FOREIGN_OPEN_ORDER")
    since = min(stamp(t["order"]["validFrom"]) for t in trials.values())
    flows = {}
    for f in snap["activities"]:
        if f["activity_type"] != "FILL":
            if f.get("date", "9999") >= str(since.date()):
                raise ValueError("UNATTRIBUTED_ACCOUNT_ACTIVITY")
            continue
        at = stamp(f["transaction_time"])
        if f["order_id"] in ids:
            ticket, role = ids[f["order_id"]]
            order = trials[ticket]["order"]
            if not stamp(trials[ticket]["order"]["validFrom"]) <= at <= snap["at"]:
                raise ValueError("TRIAL_EXECUTION_TIME")
            if (
                (role == "entry" and D(f["price"]) > D(order["limit"]))
                or (role in ("limit", "ocoTarget") and D(f["price"]) < D(order["target"]))
                or (role == "ioc" and D(f["price"]) < D(exits[ticket]["claims"]["IOC"]["floor"]))
            ):
                raise ValueError("TRIAL_LIMIT_EXECUTION_CONFLICT")
            flows.setdefault(ticket, {})[f["id"]] = (
                at,
                D(f["qty"]) * (1 if role == "entry" else -1),
            )
        elif at >= since or f["id"] in executions:
            raise ValueError("FOREIGN_EXECUTION")
    for events in flows.values():
        balance = D(0)
        for _, delta in sorted(events.values(), key=lambda e: (e[0], -e[1])):
            balance += delta
            if not 0 <= balance <= 1:
                raise ValueError("TRIAL_EXECUTION_SEQUENCE")
    positions = [r for r in snap["positions"] if r["asset_id"] == asset or r["symbol"] == "AAPL"]
    if (
        len(positions) > 1
        or any(
            r["asset_id"] != asset or r["symbol"] != "AAPL" or r["side"] != "long"
            for r in positions
        )
        or sum(D(amount(r["qty"])) for r in positions) != sum(D(v["owned"]) for v in lots.values())
    ):
        raise ValueError("AGGREGATE_INVENTORY_MISMATCH")
    return dict(lots=lots, orders=ids, executions=executions, blockers=sorted(blockers))


def exit_lineage(ticket, order, group, evidence):
    """Resolve only exact, precommitted timed exits for this ticket's two original legs."""
    from app.services.validation_exit_recovery import action

    claims = evidence["claims"]
    found = evidence["found"]
    if (
        not claims
        or set(group) != {"entry", "limit", "stop"}
        or (
            set(claims)
            not in ({"CANCEL_PAIR"}, {"CANCEL_PAIR", "IOC"}, {"CANCEL_PAIR", "IOC", "RECOVERY_OCO"})
            or set(found) != set(claims) - {"CANCEL_PAIR"}
        )
    ):
        raise ValueError("EXIT_CLAIM_SEQUENCE_CHANGED")
    legs = [group["limit"]["id"], group["stop"]["id"]]
    for k, v in claims.items():
        expected = action(ticket, k, legs)
        if k == "IOC":
            floor = D(amount(v["floor"]))
            if not 0 < D(order["tick"]) <= floor:
                raise ValueError("EXIT_FLOOR_INVALID")
            expected["floor"] = v["floor"]
        if v != expected:
            raise ValueError("EXIT_CLAIM_BINDING_CHANGED")
    result = {}
    for kind, row in found.items():
        if row is None:
            continue
        if row["client_order_id"] != claims[kind]["client"]:
            raise ValueError("EXIT_CLIENT_UNRESOLVED")
        if kind == "IOC":
            if (
                row["type"] != "limit"
                or row["time_in_force"] != "ioc"
                or row.get("legs")
                or row.get("order_class") not in ("", "simple")
                or D(row["limit_price"]) != D(claims[kind]["floor"])
            ):
                raise ValueError("IOC_NATIVE_TERMS_CHANGED")
            result["ioc"] = row
        else:
            if (
                row["order_class"] != "oco"
                or row["type"] != "limit"
                or len(row.get("legs") or []) != 1
                or D(row["limit_price"]) != D(order["target"])
            ):
                raise ValueError("OCO_NATIVE_TERMS_CHANGED")
            stop = row["legs"][0]
            if (
                stop["type"] != "stop"
                or stop.get("limit_price") is not None
                or stop.get("parent_order_id", row["id"]) != row["id"]
                or stop.get("legs")
                or D(stop["stop_price"]) != D(order["stop"])
            ):
                raise ValueError("OCO_NATIVE_TERMS_CHANGED")
            result.update(ocoTarget=row, ocoStop=stop)
    for role, row in result.items():
        if (
            str(UUID(row["id"])) != row["id"]
            or row["symbol"] != "AAPL"
            or row["asset_id"] != order["asset"]
            or row["extended_hours"] is not False
            or row["side"] != "sell"
            or D(amount(row["qty"])) != 1
            or D(amount(row["filled_qty"])) > 1
            or role != "ioc"
            and row["time_in_force"] != "gtc"
        ):
            raise ValueError("EXIT_NATIVE_BINDING_CHANGED")
    return result
