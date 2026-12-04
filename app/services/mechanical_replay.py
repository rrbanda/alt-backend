"""Private, transactional v2 evidence path. No writer credentials or dispatch route."""

import json
from decimal import Decimal as D

from fastapi import HTTPException
from sqlalchemy import text

from app.research.decisions import digest
from app.services.mechanical_history import aggregate
from app.services.validation_gate import preflight


async def pin_proposal(db, proposal):
    """Record a proposed identity only. This does not enroll a grant or create an intent."""
    ticket = digest(proposal)
    old = proposal["original"]
    await db.execute(
        text("""
        INSERT INTO mechanical_pairs_v2
        (native,original,original_client,pinned_disposition,successor,successor_client,proposal)
        VALUES(:n,:old,:client,'UNKNOWN_IN_FLIGHT',:new,:next,cast(:proposal as jsonb))"""),
        dict(
            n=proposal["native"],
            old=old,
            client="pv-" + old[:40],
            new=ticket,
            next="pv2-" + ticket[:40],
            proposal=json.dumps(proposal),
        ),
    )
    return ticket


def check_capacity(original, successor_order, book, native, now):
    """Overlay only the original hold. Existing preflight charges the successor once."""
    if D(original["buyHold"]) != 1 or D(original["owned"]) or D(original["sellHold"]):
        raise ValueError("ORIGINAL_RESERVATION_CHANGED")
    total = D(original["notionalHold"]) + D(successor_order["limit"])
    if total > min(D(25000), D(book["sleeveEquity"])) * D(".20"):
        raise ValueError("AGGREGATE_SINGLE_NAME_LIMIT")
    adjusted = book | {
        "slots": book["slots"] + original["slots"],
        "sectorUsed": D(book["sectorUsed"]) + D(original["notionalHold"]),
        "openAndReservedRisk": D(book["openAndReservedRisk"]) + D(original["riskHold"]),
        **{k: D(book[k]) - D(original["cashHold"]) for k in ("freeAccountCash", "freeSleeveCash")},
    }
    preflight(successor_order, adjusted, native, now)


async def replay(
    db,
    native,
    parents,
    snap,
    now,
    *,
    unknown_sells=frozenset(),
    entry_book=None,
    exits=None,
    recovery_errors=(),
    unknown_claims=(),
):
    """Caller commits even a negative receipt. Serialize evidence for this native account."""
    await db.execute(
        text("select pg_advisory_xact_lock(hashtextextended(:k,0))"), {"k": "pv2-replay:" + native}
    )
    row = (
        (
            await db.execute(
                text("""
        SELECT v.*,t.terms,h.handoff_status FROM mechanical_pairs_v2 v
        JOIN paper_validation_tickets t ON t.id=v.original
        JOIN paper_validation_handoff_status h ON h.id=t.id
        WHERE v.native=:n"""),
                {"n": native},
            )
        )
        .mappings()
        .one()
    )
    old, new = row["original"], row["successor"]
    terms, proposal = row["terms"], row["proposal"]
    prior = (
        (
            await db.execute(
                text("""
        SELECT receipt,observed_at,blocked FROM mechanical_observations_v2
        WHERE native=:n ORDER BY seq DESC LIMIT 1"""),
                {"n": native},
            )
        )
        .mappings()
        .one_or_none()
    )
    pending = set(prior["receipt"]["unknownSells"] if prior else ()) | set(unknown_sells)
    prior_claims = prior["receipt"].get("unknownSellClaims", []) if prior else []
    claims = {tuple(v) for v in prior_claims} | set(unknown_claims)
    pending.update(t for t, _ in claims)
    holds = {t: max(1, sum(i == t for i, _ in claims)) for t in pending}
    try:
        if (
            digest(terms) != old
            or digest(proposal) != new
            or terms["native"] != native
            or proposal["native"] != native
            or proposal["original"] != old
            or proposal["scope"] != terms["scope"]
            or proposal["desk"] != terms["desk"]
        ):
            raise ValueError("TRIAL_IDENTITY_CONFLICT")
        if prior and snap["at"] < prior["observed_at"]:
            raise ValueError("OUT_OF_ORDER_BOOK")
        trials = {
            old: terms | dict(client=row["original_client"]),
            new: proposal | dict(client=row["successor_client"]),
        }
        result = aggregate(
            trials,
            parents,
            snap,
            now,
            unknown_sells=holds,
            exits=exits,
        )
        # A clean CLOSE receipt supplies the pre-fill cash baseline. Later
        # adjustments or unknown activities cannot be attributed by subtraction.
        close = await db.scalar(
            text("""select body from mechanical_check_results
                    where original=:i and phase='CLOSE'"""),
            {"i": old},
        )
        result["cashReconciled"] = False
        if close and close.get("outcome") == "CONSISTENT":
            from app.brokers.alpaca_paper import stamp
            from app.services.mechanical_receipts import verified

            ctx = close["context"]
            if (
                ctx["original"] != old
                or ctx["originalClient"] != row["original_client"]
                or ctx["native"] != native
                or ctx["desk"] != terms["desk"]
                or ctx["scope"] != terms["scope"]
                or ctx["asset"] != terms["order"]["asset"]
            ):
                raise ValueError("TRIAL_CLOSE_BINDING_CONFLICT")
            await verified(db, ctx, "CLOSE")

            if any(
                f.get("id") in result["executions"]
                and stamp(f["transaction_time"]) <= stamp(close["observedAt"])
                for f in snap["activities"]
            ):
                raise ValueError("TRIAL_EXECUTION_PREDATES_BASELINE")
            expected = D(close["bookedCash"]) + sum(
                D(v["fillCashFlowUsd"]) for v in result["lots"].values()
            )
            if D(snap["bookedCash"]) != expected:
                raise ValueError("PAIR_CASH_MISMATCH")
            result["cashReconciled"] = True
        # A disappearing execution, changed role or replacement parent cannot wash
        # away an earlier observation on restart, even if the book balances.
        if prior:
            for field in ("orders", "executions"):
                last = prior["receipt"].get(field, {})
                if any(result[field].get(key) != value for key, value in last.items()):
                    raise ValueError("TRIAL_HISTORY_REGRESSED")
            reverse = {tuple(v): k for k, v in result["orders"].items()}
            if len(reverse) != len(result["orders"]):
                raise ValueError("TRIAL_LINEAGE_CONFLICT")
        # Release only a sell hold proved spent by an exact, fully filled
        # committed order and its independent execution activity. Never on
        # an empty lookup, cancellation or expiration. Keep the entry latch.
        resolved = set()
        for t, kind in claims:
            row_exit = (exits or {}).get(t, {}).get("found", {}).get(kind)
            if (
                kind == "IOC"
                and row_exit
                and row_exit["status"] == "filled"
                and D(row_exit["filled_qty"]) == D(row_exit["qty"]) == 1
                and result["orders"].get(row_exit["id"]) == [t, "ioc"]
                and row_exit["id"] not in snap["openOrderIds"]
                and D(result["lots"][t]["owned"]) == 0
            ):
                resolved.add((t, kind))
        if resolved:
            claims -= resolved
            pending -= {t for t, _ in resolved if not any(i == t for i, _ in claims)}
            holds = {t: max(1, sum(i == t for i, _ in claims)) for t in pending}
            result.update(aggregate(trials, parents, snap, now, unknown_sells=holds, exits=exits))
        if row["handoff_status"] != "UNKNOWN_IN_FLIGHT":
            result["blockers"].append("ORIGINAL_IDENTIFIED")
        if entry_book is not None and not result["blockers"]:
            check_capacity(result["lots"][old], proposal["order"], entry_book, native, now)
    except (KeyError, TypeError, ArithmeticError, ValueError, HTTPException) as exc:
        # Preserve the high-water marks when evidence regresses. Caller receives
        # an incident, never an exception that would roll the latch back.
        result = {k: prior["receipt"].get(k, {}) if prior else {} for k in ("orders", "executions")}
        result["blockers"] = [str(exc) if isinstance(exc, ValueError) else "BOOK_UNVERIFIED"]
    result["blockers"].extend(recovery_errors)
    old_lot = result.get("lots", {}).get(old)
    # A late parent is never an instruction to submit a new sell. Escalate
    # if its broker bracket cannot be proved, including malformed leg evidence.
    old_parent = parents.get(old)
    prior_lot = prior["receipt"].get("lots", {}).get(old) if prior else None
    if (
        old_lot
        and D(old_lot["owned"]) > D(old_lot["covered"])
        or not old_lot
        and (old_parent is not None or prior_lot and D(prior_lot["owned"]) > 0)
    ):
        from sqlalchemy.dialects.postgresql import insert

        from app.models.alert import Alert

        result["blockers"].append("ORIGINAL_PROTECTION_UNVERIFIED")
        await db.execute(
            insert(Alert)
            .values(
                id=digest([old, "ORIGINAL_PROTECTION_UNVERIFIED"]),
                scope=terms["scope"],
                account_id=terms["desk"],
                severity="CRITICAL",
                alert_type="ORIGINAL_PROTECTION_UNVERIFIED",
                message="Original Paper bracket coverage unverified. Block entries; separate authorization required for remediation.",  # noqa: E501
            )
            .on_conflict_do_nothing()
        )
    result["unknownSells"] = sorted(pending)
    result["unknownSellClaims"] = sorted(claims)
    blocked = bool(result["blockers"] or prior and prior["blocked"])
    await db.execute(
        text("""
        INSERT INTO mechanical_observations_v2(native,observed_at,receipt,blocked)
        VALUES(:n,:at,cast(:r as jsonb),:blocked)"""),
        dict(
            n=native,
            at=max(now, prior["observed_at"]) if prior else now,
            r=json.dumps(result),
            blocked=blocked,
        ),
    )
    # A clean replay is not authority to enter.
    return dict(receipt=result, latched=blocked, eligible=False)
