"""AR-002/003/004: classify a bounded one-share exit; no broker I/O."""

from datetime import timedelta
from decimal import Decimal

from app.brokers.alpaca_paper import stamp
from app.research.alt_mom import ET, exit_window

POLICY = "NATIVE_BRACKET_THEN_TIMED_EXIT_V1"


def window(order):
    """A different window, floor, or price policy requires different owner-approved bytes."""
    day = stamp(order["validFrom"]).astimezone(ET).date()
    start, cutoff = exit_window(day)
    x = order["timeExit"]
    if (
        order["exitPolicy"] != POLICY
        or stamp(x["from"]) != start
        or stamp(x["until"]) != cutoff
        or x["side"] != "sell"
        or x["qty"] != 1
        or x["extendedHours"] is not False
        or x["orderType"] != "limit"
        or x["timeInForce"] != "ioc"
        or not Decimal(0) < Decimal(x["minPrice"]) <= Decimal(order["limit"])
    ):
        raise ValueError("TIME_EXIT_TERMS_INVALID")
    return start, cutoff


def next_action(order, parent, receipt, open_ids, claims, clock, quote, now):
    """Only two possible writes: cancel a positively identified active pair, then
    one bounded IOC sell. A consumed sell claim is lookup-only on every restart.
    """
    start, cutoff = window(order)
    if claims.get("close"):
        return "LOOKUP_CLOSE"
    if receipt["state"] in {"NO_FILL", "CLOSED"}:
        return receipt["state"]
    if now < start:
        return "MONITOR"
    if (
        not clock["is_open"]
        or now >= cutoff
        or not timedelta(0) <= now - stamp(clock["timestamp"]) <= timedelta(seconds=5)
    ):
        return "EXIT_PENDING"
    if (
        parent["status"] != "filled"
        or Decimal(parent["filled_qty"]) != 1
        or Decimal(receipt["owned"]) != 1
    ):
        return "RECONCILE"
    leg_list = parent.get("legs") or []
    kids = {k["type"]: k for k in leg_list}
    if len(leg_list) != 2 or set(kids) != {"limit", "stop"}:
        return "RECONCILE"
    target, stop = kids["limit"], kids["stop"]
    if not quote or not timedelta(0) <= now - stamp(quote["t"]) <= timedelta(seconds=10):
        return "EXIT_PENDING"
    if (
        not Decimal(0) < Decimal(str(quote["bp"])) <= Decimal(str(quote["ap"]))
        or Decimal(str(quote["bp"])) < Decimal(order["timeExit"]["minPrice"])
        or min(Decimal(str(quote[k])) for k in ("bs", "as")) < 1
        or quote.get("bx") != "V"
        or quote.get("ax") != "V"
        or quote.get("c") != ["R"]
    ):
        return "EXIT_PENDING"
    if not claims.get("cancel"):
        if (
            receipt["state"] == "PROTECTED"
            and open_ids == {stop["id"], target["id"]}
            and all(k["status"] == "new" for k in leg_list)
        ):
            return "CANCEL_PAIR"
        return "EXIT_PENDING"
    if claims["cancel"] != [target["id"], stop["id"]]:
        return "RECONCILE"
    if not open_ids and all(
        k["status"] in {"expired", "canceled"} and Decimal(k["filled_qty"]) == 0 for k in leg_list
    ):
        return "CLOSE"
    return "RECONCILE"
