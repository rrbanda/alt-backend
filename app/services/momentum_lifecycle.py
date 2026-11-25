"""ALT-MOM-01: one idempotent action from a fresh reconciled Paper book."""

from datetime import datetime
from decimal import Decimal as D
from uuid import UUID

from app.research import alt_mom as m
from app.research.decisions import digest
from app.services.bracket_certification import BRACKETS, STANDING, VALIDATION
from app.services.fill_evidence import observed_fills


def whole(value):
    n = D(str(value))
    if not n.is_finite() or n < 0 or n != int(n):
        raise ValueError("MOM_QUANTITY_UNKNOWN")
    return int(n)


def next_step(plan, book, claims, now):
    """Returns (disposition, proposed write or None). Each existing POST is looked up;
    every DELETE is keyed to its immutable native order id, not to a retry number.
    """
    asset, symbol = plan["asset"], plan["symbol"]
    close = book["sessionClose"]
    session = now.astimezone(m.ET).date()
    dates = m.schedule(session, session)
    if (
        dates.get(session) != close
        or not book["isOpen"]
        or not 0 <= (now - book["clockAt"]).total_seconds() <= 5
    ):
        return "SESSION_UNAVAILABLE", None
    due, cutoff = m.exit_window(session)
    expired = now >= plan["expires"]
    validation = plan["groupMode"] == VALIDATION
    if now < plan["approvedFrom"] or (
        expired and (plan["groupMode"] not in (STANDING, VALIDATION) or not claims)
    ):
        return "AUTHORITY_EXPIRED", None

    def action(kind, key, **kw):
        if expired and not (validation and kind == "CANCEL_PARENT"):
            return "AUTHORITY_EXPIRED", None
        id = "mom-" + digest([plan["scope"], plan["account"], plan["id"], kind, key])[:40]
        if id in claims:
            return "LOOKUP_ONLY", None
        return kind, dict(id=id, kind=kind, key=key, **kw)

    parents = [c for c in claims.values() if c["kind"] == "ENTRY"]
    if not parents:
        if claims:
            raise ValueError("ENTRY_CLAIM_MISSING")
        if not plan["entryAt"] <= now < plan["entryDeadline"] or now >= book["quoteUntil"]:
            return "ENTRY_SKIPPED", None
        if book.get("earningsUnknown") or book["earningsDue"]:
            return "ENTRY_SKIPPED", None
        if book["owned"] or book["workingIds"]:
            return "ENTRY_SKIPPED", None
        lim = D(plan["limit"])
        bid, ask = book["bid"], book["ask"]
        if not D(plan["stop"]) < bid <= ask <= lim or 2 * (ask - bid) > (ask + bid) * D(".0015"):
            return "ENTRY_SKIPPED", None
        return action("ENTRY", "entry", qty=plan["units"], limit=plan["limit"])
    if len(parents) != 1:
        raise ValueError("MULTIPLE_PARENT_CLAIMS")
    lookup = book["orders"]
    activities = book["activities"]
    ids = set()
    working = set()
    sold = covered = 0

    def check(row, side, qty, wire, typ, tif):
        native = str(UUID(row["id"]))
        if (
            native in ids
            or row["asset_id"] != asset
            or row["symbol"] != symbol
            or row["side"] != side
            or row["type"] != typ
            or row["time_in_force"] != tif
            or row.get("extended_hours") is not False
            or whole(row["qty"]) > qty
        ):
            raise ValueError("MOM_NATIVE_BINDING_UNKNOWN")
        if wire and row["client_order_id"] != wire:
            raise ValueError("MOM_CLIENT_ID_CHANGED")
        ids.add(native)
        state = row["status"]
        done = whole(row["filled_qty"])
        if (
            done > whole(row["qty"])
            or (state == "new" and done)
            or (state == "partially_filled" and not 0 < done < whole(row["qty"]))
            or (state == "filled" and done != whole(row["qty"]))
        ):
            raise ValueError("MOM_NATIVE_STATE_CONFLICT")
        if state in {"new", "partially_filled"}:
            working.add(native)
        elif state not in {"canceled", "expired", "filled", "rejected"}:
            raise ValueError("MOM_ORDER_UNKNOWN")
        if done or any(f["order_id"] == native for f in activities):
            total, _, _, gap = observed_fills(row, activities)
            if gap or whole(total) != done:
                raise ValueError("MOM_ACTIVITY_GAP")
        return done

    bracket = plan["groupMode"] in BRACKETS
    pc = parents[0]
    parent = lookup[pc["id"]]
    bought = check(parent, "buy", plan["units"], pc["id"], "limit", "gtc" if bracket else "day")
    if (
        D(parent["limit_price"]) != D(plan["limit"])
        or whole(parent["qty"]) != plan["units"]
        or (not bracket and (parent.get("legs") or parent.get("order_class") not in {"", "simple"}))
        or (bracket and parent.get("order_class") != "bracket")
    ):
        raise ValueError("MOM_PARENT_CHANGED")
    fills = {f["id"]: f for f in activities if f["order_id"] == parent["id"]}
    active = []
    groups = []
    assigned = set()
    closing = False
    dormant = set()
    confirmed_contingent = False
    if bracket:
        children = parent.get("legs") or []
        pair = {k["type"]: k for k in children}
        if len(children) != 2 or set(pair) != {"limit", "stop"}:
            raise ValueError("BRACKET_CHILD_IDENTITIES_UNKNOWN")
        tp, sl = pair["limit"], pair["stop"]
        if (
            D(tp["limit_price"]) != D(plan["target"])
            or D(sl["stop_price"]) != D(plan["stop"])
            or sl.get("limit_price") is not None
        ):
            raise ValueError("BRACKET_EXIT_TERMS_CHANGED")
        for child in children:
            if child["status"] == "held":
                # A contingent leg is not working protection. It may nevertheless
                # be included in an open-orders response; never sell alongside it.
                if (
                    child["id"] in ids
                    or child["asset_id"] != asset
                    or child["symbol"] != symbol
                    or child["side"] != "sell"
                    or child["time_in_force"] != "gtc"
                    or child.get("extended_hours") is not False
                    or whole(child["filled_qty"])
                    or whole(child["qty"]) > plan["units"]
                    or any(f["order_id"] == child["id"] for f in activities)
                ):
                    raise ValueError("BRACKET_CONTINGENCY_UNKNOWN")
                dormant.add(str(UUID(child["id"])))
                ids.add(child["id"])
            else:
                sold += check(child, "sell", plan["units"], None, child["type"], "gtc")
        openlegs = [k for k in children if k["id"] in working]
        if (
            (plan.get("automation") or validation)
            and bought
            and parent["status"] == "filled"
            and openlegs
        ):
            from app.services.auto_ranked_pilot import VERSION

            direct = book.get("directChildren", {})
            by_id = {r["id"]: r for r in book.get("openRows", [])}
            fields = (
                "id",
                "asset_id",
                "symbol",
                "side",
                "qty",
                "filled_qty",
                "status",
                "type",
                "time_in_force",
                "extended_hours",
                "limit_price",
                "stop_price",
                "client_order_id",
                "order_class",
            )
            if (
                (not validation and plan["automation"] != VERSION)
                or set(direct) != {tp["id"], sl["id"]}
                or any(
                    any(k.get(f) != direct[k["id"]].get(f) for f in fields)
                    or any(
                        r.get("parent_order_id", parent["id"]) != parent["id"]
                        or r.get("replaced_by")
                        or r.get("replaces")
                        for r in (k, direct[k["id"]])
                    )
                    or (
                        k["id"] in book["workingIds"]
                        and (
                            k["id"] not in by_id
                            or any(k.get(f) != by_id[k["id"]].get(f) for f in fields)
                        )
                    )
                    for k in children
                )
            ):
                raise ValueError("PILOT_DIRECT_BRACKET_PROOF_MISSING")
            confirmed_contingent = (
                bought == plan["units"] == 1
                and sold == 0
                and tp["status"] == "new"
                and sl["status"] == "held"
                and tp["id"] in book["workingIds"]
                and all(whole(k["qty"]) == 1 and whole(k["filled_qty"]) == 0 for k in children)
            )
            if confirmed_contingent:
                openlegs = children
        if openlegs:
            if (
                len(openlegs) != 2
                or (dormant and not confirmed_contingent)
                or any(whole(k["qty"]) - whole(k["filled_qty"]) != bought - sold for k in openlegs)
            ):
                raise ValueError("BRACKET_COVERAGE_UNKNOWN")
            active.append((pc, tp, sl))
            covered = bought - sold
        elif (
            bought > sold
            and not dormant
            and parent["status"] == "filled"
            and not any(
                c["kind"] == "CANCEL_GROUP" and c["key"] == tp["id"] for c in claims.values()
            )
        ):
            raise ValueError("BRACKET_PROTECTION_LOST")
    for c in claims.values():
        if c["kind"] == "OCO":
            row = lookup[c["id"]]
            children = row["legs"]
            if (
                row["order_class"] != "oco"
                or len(children) != 1
                or D(row["limit_price"]) != D(plan["target"])
            ):
                raise ValueError("MOM_OCO_CHANGED")
            child = children[0]
            if D(child["stop_price"]) != D(plan["stop"]) or child.get("limit_price") is not None:
                raise ValueError("MOM_STOP_CHANGED")
            n = check(row, "sell", c["qty"], c["id"], "limit", "gtc") + check(
                child, "sell", c["qty"], None, "stop", "gtc"
            )
            if n > c["qty"]:
                raise ValueError("MOM_OCO_OVERFILL")
            sold += n
            groups.append(c)
            if not set(c["fills"]) <= fills.keys():
                raise ValueError("MOM_FILL_HISTORY_CHANGED")
            assigned.update(c["fills"])
            leaves = c["qty"] - n
            openlegs = [k for k in (row, child) if k["id"] in working]
            if openlegs:
                if len(openlegs) != 2 or any(
                    whole(k["qty"]) - whole(k["filled_qty"]) != leaves for k in openlegs
                ):
                    raise ValueError("MOM_OCO_COVERAGE_UNKNOWN")
                active.append((c, row, child))
                covered += leaves
            elif leaves and not any(
                v["kind"] == "CANCEL_GROUP" and v["key"] == row["id"] for v in claims.values()
            ):
                raise ValueError("MOM_UNATTRIBUTED_PROTECTION_LOSS")
        elif c["kind"] == "CLOSE":
            closing = True
            sold += check(lookup[c["id"]], "sell", c["qty"], c["id"], "market", "day")
    owned = book["owned"]
    if (
        owned != bought - sold
        or covered > owned
        or working != set(book["workingIds"]) - dormant
        or any(f.get("symbol") == symbol and f["order_id"] not in ids for f in activities)
    ):
        raise ValueError("MOM_OWNERSHIP_UNKNOWN")
    if plan["groupMode"] == "AGGREGATE" and len(active) > 1:
        raise ValueError("MOM_MULTIPLE_ACTIVE_AGGREGATES")
    parent_live = parent["id"] in working
    if closing:
        return ("CLOSED" if not owned and not working else "EXIT_PENDING"), None
    missed_parent = now >= plan["cancelAt"]
    eligible_exit = not validation and (session >= plan["session15"] or book["earningsDue"])
    resizing = plan["groupMode"] == "AGGREGATE" and bool(active) and covered < owned
    if parent_live and (missed_parent or resizing):
        step = action("CANCEL_PARENT", parent["id"])
        if step[1] or resizing:
            return step
    if bracket and dormant and not confirmed_contingent and (owned or not parent_live):
        return (
            "BRACKET_PARTIAL_UNPROTECTED" if parent_live else "BRACKET_CONTINGENCY_UNKNOWN"
        ), None
    if not owned and not working and not parent_live:
        return "CLOSED", None
    if eligible_exit and now >= cutoff:
        return "EXIT_PENDING", None
    exiting = eligible_exit and now >= due
    if (exiting or resizing) and active:
        if parent_live:
            return "RECONCILE_PARENT", None
        if now >= cutoff:
            return "EXIT_PENDING" if exiting else "RESIZE_PENDING", None
        if any(k["status"] == "partially_filled" for _, row, child in active for k in (row, child)):
            return "RECONCILE_ELECTED_EXIT", None
        c, row, _ = active[0]
        if resizing and not exiting and not plan.get("resizeSeconds"):
            return "RESIZE_PENDING", None
        return action(
            "CANCEL_GROUP", row["id"], group=c["id"], purpose="EXIT" if exiting else "GROW"
        )
    if exiting and owned and not parent_live and not working:
        return action("CLOSE", "close", qty=owned)
    if owned > covered:
        if validation:
            raise ValueError("VALIDATION_NATIVE_PROTECTION_UNVERIFIED")
        if bracket and parent_live:
            return "BRACKET_PARTIAL_UNPROTECTED", None
        new = sorted(fills.keys() - assigned)
        if plan["groupMode"] == "PER_FILL":
            if not new:
                raise ValueError("MOM_UNEXPLAINED_UNPROTECTED_SHARES")
            ref = new[0]
            qty = whole(fills[ref]["qty"])
            refs = [ref]
        elif plan["groupMode"] == "AGGREGATE" or bracket:
            if active:
                raise ValueError("MOM_COMPETING_AGGREGATE")
            # Only terminal predecessors advance the generation, never a lost ACK.
            ref = digest(sorted(c["id"] for c in groups))
            qty = owned
            refs = sorted(fills)
            if groups and (parent_live or working or now >= cutoff):
                return "RESIZE_PENDING", None
            if groups:
                old = {c["id"] for c in groups}
                latest = [
                    c
                    for c in claims.values()
                    if c["kind"] == "CANCEL_GROUP"
                    and c["group"] in old
                    and c.get("purpose") == "GROW"
                ]
                if (
                    not latest
                    or not plan.get("resizeSeconds")
                    or now >= max(datetime.fromisoformat(c["resizeUntil"]) for c in latest)
                ):
                    return "RESIZE_PENDING", None
        else:
            raise ValueError("MOM_UNQUALIFIED_OCO_MODE")
        if qty > owned - covered:
            raise ValueError("MOM_OVERSELL")
        return action("OCO", ref, qty=qty, fills=refs)
    return (
        "EARNINGS_EVIDENCE_UNKNOWN"
        if book.get("earningsUnknown") and covered
        else "PROTECTED"
        if covered
        else "ENTRY_WORKING"
    ), None
