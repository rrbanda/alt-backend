"""AR-002/003, BT1: durable parent/stop claims and independent fill/position reconciliation."""

from datetime import UTC, datetime
from decimal import Decimal as D
from hashlib import sha256

import json
import httpx
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.brokers import postfill
from app.config import settings
from app.database import async_session_factory
from app.models.alert import Alert
from app.models.gate import TradingGate
from app.models.order import OrderProjection, OrderWalEvent
from app.models.protection import ManagedEntry, ProtectionLot
from app.models.ticket import TicketClaim
from app.services import ticket_service as ts
from app.services.fill_evidence import observed_fills
from app.services.grant_budget import verify_charge

FAILURES = (HTTPException, httpx.HTTPError, ValueError, KeyError, TypeError, ArithmeticError)


def frozen_entry(t, leg, owner, grant_digest):
    from app.services.protected_test import direct

    return dict(
        profile=postfill.PROFILE,
        quotePolicy=t.quote_policy,
        **({"dayCandidate": t.day_candidate} if t.day_candidate else {}),
        **(
            {
                "paperFunding": json.loads(t.broker_balance_terms),
                "feeUsd": json.loads(t.broker_balance_terms)["feeUsd"]
                if t.day_candidate
                else ts._decimal(t.conformance_fee_usd),
            }
            if t.broker_balance_terms
            else {}
        ),
        dedicatedAccount=direct(t) and t.inventory_digest is None,
        **({"unrelatedInventoryDigest": t.inventory_digest} if t.inventory_digest else {}),
        mode="PAPER",
        account=leg.broker_account_ref,
        deskAccount=leg.account_id,
        asset=t.instrument_id,
        symbol=t.display_ticker,
        role="ENTRY",
        qty=ts._decimal(leg.quantity),
        price=ts._decimal(t.bound_price),
        stopPrice=ts._decimal(t.stop_price),
        clientId=leg.id,
        ticketId=t.id,
        manifestDigest=t.manifest_digest,
        grantDigest=grant_digest,
        expiresAt=t.expires_at.isoformat(),
        owner=owner,
    )


async def stage(db, t, leg, user):
    from app.services.protected_test import direct

    a = await verify_charge(db, t, leg)
    if not direct(t) and (
        not a
        or a.actor != user.id
        or a.requested_limits.get("protectionPolicy") != postfill.PROFILE
    ):
        return
    terms = frozen_entry(
        t, leg, user.id, t.manifest_digest if direct(t) else a.signed_grant["digest"]
    )
    postfill.payload(terms)
    db.add(ManagedEntry(leg_id=leg.id, scope=user.scope, terms=terms, state="PENDING"))
    await db.flush()


def bound(entry, scope):
    if (
        not entry
        or entry.scope != scope
        or scope != settings.gate_scope
        or settings.TRADING_MODE != "PAPER"
    ):
        raise ValueError("Managed entry not in this paper deployment")


async def _entry_authority(db, e, terms):
    t = await ts.get_ticket(db, terms["ticketId"], e.scope, lock=True)
    legs = await ts.get_ticket_legs(db, t.id, e.scope, lock=True)
    claim = await db.get(TicketClaim, t.id)
    if (
        not claim
        or claim.actor != terms["owner"]
        or t.status != "AUTHORIZED"
        or claim.channel != "GATEWAY"
    ):
        raise ValueError("Gateway claim required")
    signed = await ts.checked_dispatch_manifest(db, t, legs)
    if (
        claim.manifest != signed.decode()
        or sha256(signed).hexdigest() != terms["manifestDigest"]
        or not t.quote_policy
        or t.quote_policy != terms.get("quotePolicy")
    ):
        raise ValueError("Manifest changed")
    from app.services.protected_test import command_key, direct

    if settings.INSTALLATION_ID.startswith("paper-conformance-") and not direct(t):
        raise ValueError("Dedicated worker requires an independent signed ticket")

    a = await verify_charge(db, t, legs[0])
    if t.day_candidate:
        from app.services.day_review import before_placement

        await before_placement(
            db,
            t,
            legs,
            claim.actor,
            bool(a and a.requested_limits.get("entryApproval") == "DAY_SESSION_AUTO_V1"),
        )
        if t.broker_balance_terms:
            from app.models.risk import Reservation
            from sqlalchemy import func

            current = await db.scalar(
                select(
                    func.coalesce(func.sum(Reservation.reserved_usd + Reservation.fee_usd), 0)
                ).where(
                    Reservation.scope == t.scope,
                    Reservation.account_id == legs[0].account_id,
                    Reservation.ticket_id != t.id,
                    Reservation.status == "ACTIVE",
                )
            )
            if current > D(json.loads(t.broker_balance_terms)["otherReservedUsd"]):
                raise ValueError("New account commitments require fresh DAY underwriting")
    expected = frozen_entry(
        t,
        legs[0],
        claim.actor,
        t.manifest_digest if direct(t) else a.signed_grant["digest"] if a else None,
    )
    # Staged rows from 0022 can carry PostgreSQL NUMERIC scale (e.g. "3.000").
    # Accept only trailing fractional zeroes, never another economic value.
    normalized = dict(terms)
    for field in ("qty", "price", "stopPrice"):
        value = normalized.get(field)
        if isinstance(value, str) and value.count(".") == 1 and value.split(".")[1].isdigit():
            normalized[field] = value.rstrip("0").rstrip(".")
    if (
        e.leg_id != legs[0].id
        or normalized.get("dedicatedAccount") is not expected["dedicatedAccount"]
        or normalized != expected
    ):
        raise ValueError("Dispatch payload differs from frozen ticket")
    if direct(t):
        if (
            a is not None
            or claim.scope != e.scope
            or claim.command_key != command_key(legs[0])
            or terms["grantDigest"] != t.manifest_digest
            or terms["clientId"] != legs[0].id
            or claim.actor != settings.OWNER_SUBJECT
        ):
            raise ValueError("Independent test claim mismatch")
        await ts.verify_signer(
            db, claim.actor, claim.scope, claim.enrolled_key_id, claim.signature_hex, signed
        )
    elif a and a.requested_limits.get("entryApproval") == "OWNER_REVIEW":
        if (
            a.actor != claim.actor
            or claim.scope != e.scope
            or terms["grantDigest"] != a.signed_grant["digest"]
        ):
            raise ValueError("Review grant or owner changed")
        await ts.verify_signer(
            db, claim.actor, claim.scope, claim.enrolled_key_id, claim.signature_hex, signed
        )
    elif (
        not a
        or a.signed_grant["digest"] != terms["grantDigest"]
        or claim.signature_hex != a.signed_grant["signature"]
        or claim.scope != e.scope
        or claim.command_key != f"scheduled:{t.id}"
        or terms["clientId"] != legs[0].id
    ):
        raise ValueError("Grant or exclusive claim changed")


async def start_entry(leg_id, *, sessions=async_session_factory):
    postfill.enabled()
    async with sessions.begin() as db:
        gate = await ts.locked_gate(db, settings.gate_scope)
        e = await db.get(ManagedEntry, leg_id, with_for_update=True)
        bound(e, settings.gate_scope)
        if e.state != "PENDING":
            return
        terms = e.terms
        if datetime.now(UTC) >= datetime.fromisoformat(terms["expiresAt"]):
            # An expired intent that never reached a send claim must not
            # starve the rest of the queue. Retain its reservation for review.
            p = await db.scalar(
                select(OrderProjection).where(OrderProjection.leg_id == leg_id).with_for_update()
            )
            events = (
                await db.scalars(
                    select(OrderWalEvent.event_type).where(
                        OrderWalEvent.leg_id == leg_id, OrderWalEvent.scope == e.scope
                    )
                )
            ).all()
            if not p or p.status != "INTENT" or events != ["INTENT"]:
                await incident(db, e, "ENTRY_ATTEMPT_CONFLICT")
                return
            e.state = "EXPIRED_UNSENT"
            p.reconciliation_status = "ENTRY_EXPIRED_UNSENT"
            p.updated_at = datetime.now(UTC)
            return
        if gate != "OPEN":
            return
        # Gate lock serializes competing send claims across distinct tickets.
        if await db.scalar(
            select(ManagedEntry.leg_id)
            .where(ManagedEntry.scope == e.scope, ManagedEntry.state == "UNKNOWN")
            .limit(1)
        ):
            return
        await _entry_authority(db, e, terms)
        p = await db.scalar(
            select(OrderProjection).where(OrderProjection.leg_id == leg_id).with_for_update()
        )
        if not p or p.status != "INTENT":
            raise ValueError("No unique pending intent")
        e.state = p.status = "UNKNOWN"
        p.updated_at = datetime.now(UTC)
        db.add(OrderWalEvent(scope=e.scope, leg_id=leg_id, event_type="DISPATCH_STARTED"))
    # After this commit only GET is allowed on restart, even if we die before POST.
    try:
        if datetime.now(UTC) >= datetime.fromisoformat(terms["expiresAt"]):
            return True

        async def prewrite():
            async with sessions.begin() as db:
                if await ts.locked_gate(db, settings.gate_scope) != "OPEN":
                    raise ValueError("Gate changed before send")
                current = await db.get(ManagedEntry, leg_id, with_for_update=True)
                if not current or current.state != "UNKNOWN" or current.terms != terms:
                    raise ValueError("Entry claim changed")
                await _entry_authority(db, current, terms)

        row = await postfill.send(terms, prewrite=prewrite)
        obs = postfill.verify(terms, row)
        async with sessions.begin() as db:
            e = await db.get(ManagedEntry, leg_id, with_for_update=True)
            if e.observation is None:
                e.observation = obs
                e.state = "OBSERVED"
    except FAILURES:
        return True
    return True


async def incident(db, e, reason):
    """Persist freeze and critical alert together. Recovery never automatically reopens."""
    env, install = e.scope.split(":", 1)
    await db.execute(
        insert(TradingGate)
        .values(
            environment=env,
            installation_id=install,
            gate_status="FROZEN",
            updated_by="postfill-monitor",
        )
        .on_conflict_do_update(
            index_elements=["environment", "installation_id"],
            set_={"gate_status": "FROZEN", "updated_by": "postfill-monitor"},
        )
    )
    ident = sha256((e.scope + ":" + e.leg_id + ":" + reason).encode()).hexdigest()
    await db.execute(
        insert(Alert)
        .values(
            id=ident,
            scope=e.scope,
            account_id=e.terms["deskAccount"],
            severity="CRITICAL",
            alert_type=reason,
            message="Managed protection requires reconciliation: " + reason,
        )
        .on_conflict_do_nothing(index_elements=["id"])
    )
    p = await db.scalar(
        select(OrderProjection).where(OrderProjection.leg_id == e.leg_id).with_for_update()
    )
    if p and reason not in {
        "STOP_PROTECTION_GAP",
        "SESSION_20_REVIEW_REQUIRED",
        "SESSION_20_OVERDUE",
    }:
        p.protection_status = "UNCONFIRMED"
        p.reconciliation_status = reason


async def observe_stop(lot_id, raw, sessions):
    async with sessions.begin() as db:
        lot = await db.get(ProtectionLot, lot_id, with_for_update=True)
        obs = postfill.verify(lot.terms, raw)
        if lot.native_id and lot.native_id != obs["brokerId"]:
            raise ValueError("Native ID changed")
        if lot.observed and datetime.fromisoformat(obs["observedAt"]) < datetime.fromisoformat(
            lot.observed["observedAt"]
        ):
            return
        lot.native_id = obs["brokerId"]
        lot.observed = obs
        lot.state = {
            "new": "WORKING",
            "partially_filled": "PARTIAL",
            "filled": "FILLED",
            "rejected": "INACTIVE",
            "canceled": "INACTIVE",
            "expired": "INACTIVE",
        }.get(obs["status"], "UNKNOWN")


async def reconcile(leg_id, *, sessions=async_session_factory):
    """Every cycle re-reads parent, activities, stops, open sells and actual position."""
    postfill.enabled()
    from app.brokers import auction
    from app.services import auction_gateway as gateway
    from app.services import day_gateway
    from app.services.auction_plan import choose

    async with sessions() as db:
        e = await db.get(ManagedEntry, leg_id)
        bound(e, settings.gate_scope)
        if e.state in {"PENDING", "EXPIRED_UNSENT"}:
            return
        terms = e.terms
        lots = (await db.scalars(select(ProtectionLot).where(ProtectionLot.leg_id == leg_id))).all()
        known = [(l.id, l.terms) for l in lots if l.state != "PENDING"]
        attempts = await gateway.history(db, leg_id)
        day = "dayCandidate" in terms
        cls = next((a for a in attempts if a["action"] in {"SUBMIT_CLS", day_gateway.CLOSE}), None)
    from app.brokers import alpaca_paper as broker

    try:
        parent = await postfill.lookup(terms)
        obs = postfill.verify(terms, parent)
        cls_id = None
        cls_qty = D(0)
        if cls:
            cls_row = await postfill.lookup(terms | dict(clientId=cls["id"]))
            cls_id, cls_qty = auction.verify_close(terms, cls, cls_row)
        stops = {}
        for lid, stop_terms in known:
            stops[lid] = await postfill.lookup(stop_terms)
            await observe_stop(lid, stops[lid], sessions)
        fills = await broker.read(
            "/account/activities/FILL",
            {"page_size": settings.ALPACA_FILL_PAGE_SIZE, "direction": "desc"},
            shape=list,
        )
        for stop in stops.values():
            if D(broker.amount(stop["filled_qty"])) > 0 and observed_fills(stop, fills)[3]:
                raise ValueError("Stop exit activities incomplete")
        if cls and cls_qty and observed_fills(cls_row, fills)[3]:
            raise ValueError("Closing auction execution not corroborated")
        positions = await broker.read("/positions", shape=list)
        open_orders = await broker.read(
            "/orders", {"status": "open", "limit": 500, "nested": "false"}, shape=list
        )
        if len(open_orders) >= 500:
            raise ValueError("Incomplete open-order coverage")
        if terms.get("unrelatedInventoryDigest") or day:
            owned_orders = {parent["id"], *(s["id"] for s in stops.values())}
            if cls_id:
                owned_orders.add(cls_id)
            if any(
                r["asset_id"] == terms["asset"] and r["id"] not in owned_orders for r in open_orders
            ):
                raise ValueError("Unattributed open order for conformance asset")
        qty = D(obs["filled"])
        if qty:
            corroborated, _, _, gap = observed_fills(parent, fills)
            if gap or D(corroborated) != qty:
                raise ValueError("Fill evidence incomplete")
        buys = {r["id"]: r for r in fills if r.get("order_id") == obs["brokerId"]}
        if not qty and buys:
            raise ValueError("Conflicting zero fill")
        if buys:
            # Balance equality can hide a manual sell followed by a buy. Do not
            # attribute replacement shares to this strategy. The entry preflight
            # observed zero inventory; require activity coverage back to that check.
            from datetime import timedelta

            floor = datetime.fromisoformat(terms["expiresAt"]) - timedelta(seconds=60)
            seen = {obs["brokerId"], *(s["id"] for s in stops.values())}
            if cls_id:
                seen.add(cls_id)
            times = [broker.stamp(f["transaction_time"]) for f in fills]
            if len(fills) >= settings.ALPACA_FILL_PAGE_SIZE and min(times) >= floor:
                raise ValueError("Incomplete execution history")
            if any(
                f.get("symbol") == terms["symbol"] and when >= floor and f["order_id"] not in seen
                for f, when in zip(fills, times, strict=True)
            ):
                raise ValueError("Unattributed execution in ownership window")
        holding = [r for r in positions if r["asset_id"] == terms["asset"]]
        if len(holding) > 1 or (holding and holding[0]["side"] != "long"):
            raise ValueError("Position mismatch")
        owned = D(broker.amount(holding[0]["qty"])) if holding else D(0)
        sells = [r for r in open_orders if r["asset_id"] == terms["asset"] and r["side"] == "sell"]
    except FAILURES:
        async with sessions.begin() as db:
            e = await db.get(ManagedEntry, leg_id)
            await incident(db, e, "ORDER_OBSERVATION_UNKNOWN")
        return
    send = []
    exit_cmd = None
    async with sessions.begin() as db:
        await ts.locked_gate(db, settings.gate_scope)  # serializes even when frozen
        e = await db.get(ManagedEntry, leg_id, with_for_update=True)
        if {a["id"] for a in attempts} != {a["id"] for a in await gateway.history(db, leg_id)}:
            return  # Another worker changed exit ownership after this sample.
        if e.observation and (
            e.observation["brokerId"] != obs["brokerId"]
            or D(e.observation["filled"]) > D(obs["filled"])
            or datetime.fromisoformat(e.observation["observedAt"])
            > datetime.fromisoformat(obs["observedAt"])
        ):
            await incident(db, e, "PARENT_OBSERVATION_CONFLICT")
            return
        e.observation = obs
        e.state = "OBSERVED"
        lots = (
            await db.scalars(
                select(ProtectionLot).where(ProtectionLot.leg_id == leg_id).with_for_update()
            )
        ).all()
        existing = {l.execution_id: l for l in lots}
        selling = sum((D(l.observed["filled"]) for l in lots if l.observed), D(0))
        ids = {l.native_id for l in lots if l.native_id}
        if cls_id:
            ids.add(cls_id)
        # Require exclusive asset ownership, no unrelated sell, consistent native
        # quantities, and full coverage of the parent fill history in this sample.
        if (
            set(existing) - set(buys)
            or owned != qty - selling - cls_qty
            or any(r["id"] not in ids for r in sells)
            or any(l.id not in stops for l in lots if l.state != "PENDING")
            or any(l.qty != D(buys[l.execution_id]["qty"]) for l in lots)
            or any(
                l.terms.get("fillPrice") != broker.amount(buys[l.execution_id]["price"])
                or l.terms.get("fillTime")
                != broker.stamp(buys[l.execution_id]["transaction_time"]).isoformat()
                for l in lots
            )
        ):
            await incident(db, e, "STOP_OWNERSHIP_CONFLICT")
            return
        projection = await db.scalar(
            select(OrderProjection).where(OrderProjection.leg_id == leg_id).with_for_update()
        )
        protection = sum(
            (
                l.qty - D(l.observed["filled"])
                for l in lots
                if l.state in {"WORKING", "PARTIAL"} and l.native_id in {r["id"] for r in sells}
            ),
            D(0),
        )
        projection.confirmed_quantity = qty
        projection.reconciliation_status = None
        projection.broker_ref = obs["brokerId"]
        projection.updated_at = datetime.now(UTC)
        projection.status = {
            "new": "ACKNOWLEDGED",
            "partially_filled": "PARTIAL_FILL",
            "filled": "FILLED",
            "canceled": "CANCELLED",
            "rejected": "REJECTED",
        }.get(obs["status"], "UNKNOWN")
        projection.protection_status = (
            "NOT_APPLICABLE"
            if owned == 0
            else "CONFIRMED"
            if owned == protection
            else "PARTIAL"
            if protection
            else "UNCONFIRMED"
        )
        if owned > protection:
            await incident(db, e, "STOP_PROTECTION_GAP")
        # A flat position alone cannot establish a stop exit: a partially
        # filled DAY parent may still buy more. Require the terminal parent,
        # all attributed sells, and agreement of fresh and persisted stop data.
        if (
            not cls
            and obs["status"] in {"filled", "canceled", "expired"}
            and qty > 0
            and owned == 0
            and selling == qty
            and set(existing) == set(buys)
            and not any(row["asset_id"] == terms["asset"] for row in open_orders)
            and all(
                lot.state == "FILLED"
                and lot.native_id == stops[lot.id]["id"]
                and stops[lot.id]["status"] == "filled"
                and D(broker.amount(stops[lot.id]["filled_qty"])) == lot.qty
                for lot in lots
            )
        ):
            projection.reconciliation_status = "STOP_CLOSED"
            return
        if cls:
            prefix = "DAY" if day else "CLS"
            e.observation = obs | (
                dict(dayOrderId=cls_id, dayFilled=str(cls_qty), dayStatus=cls_row["status"])
                if day
                else dict(
                    auctionOrderId=cls_id,
                    auctionFilled=str(cls_qty),
                    auctionStatus=cls_row["status"],
                )
            )
            projection.reconciliation_status = (
                f"{prefix}_CLOSED"
                if cls_row["status"] == "filled" and owned == 0
                else f"{prefix}_PARTIAL"
                if cls_qty
                else f"{prefix}_OBSERVED"
            )
            if owned and (
                cls_row["status"] in {"rejected", "canceled", "expired", "done_for_day"}
                or (day and datetime.now(UTC) >= datetime.fromisoformat(cls["close"]))
            ):
                await incident(db, e, f"{prefix}_RESIDUAL_REVIEW")
            return
        if day:
            try:
                reason, exit_cmd = await day_gateway.plan(
                    db, e, attempts, obs, owned, lots, sells, fills
                )
            except FAILURES:
                reason, exit_cmd = "FREEZE_DAY_EVIDENCE_UNKNOWN", None
            projection.reconciliation_status = reason
            if reason.startswith("FREEZE") or (
                reason == "RECONCILE_SESSION_ENDED"
                and (owned or obs["status"] not in {"filled", "expired", "canceled"})
            ):
                await incident(db, e, reason)
        elif owned and buys:
            from app.services.timed_exit_review import review

            try:
                reason = review(
                    min(broker.stamp(f["transaction_time"]) for f in buys.values()),
                    datetime.now(UTC),
                )
            except ValueError:
                reason = "EXIT_CALENDAR_UNKNOWN"
            if reason:
                await incident(db, e, reason)
                projection.reconciliation_status = reason
                if reason == "SESSION_20_REVIEW_REQUIRED":
                    from app.services.timed_exit_review import reviewed_remainder

                    status, _ = reviewed_remainder(
                        filled=qty,
                        owned=owned,
                        stops=[
                            (
                                l.native_id,
                                (l.observed or {}).get("status"),
                                l.qty,
                                D((l.observed or {}).get("filled", "0")),
                            )
                            for l in lots
                        ],
                        open_sells=[s["id"] for s in sells],
                    )
                    from app.services.grant_budget import timed_scope_blocker

                    ticket = await ts.get_ticket(db, terms["ticketId"], e.scope)
                    legs = await ts.get_ticket_legs(db, ticket.id, e.scope)
                    if len(legs) != 1 or legs[0].id != leg_id:
                        projection.reconciliation_status = "EXIT_OWNERSHIP_CONFLICT"
                    else:
                        authority = await timed_scope_blocker(db, ticket, legs[0], terms)
                        projection.reconciliation_status = (
                            (authority or "EXIT_PROCEDURE_UNQUALIFIED")
                            if status in {"EXIT_STOP_NOT_TERMINAL", "EXIT_REMAINDER_VERIFIED"}
                            else status
                        )
                        if authority is None:
                            from app.services.timed_exit_review import ET, session_twenty

                            first = min(broker.stamp(f["transaction_time"]) for f in buys.values())
                            step = choose(
                                parent_status=obs["status"],
                                filled=qty,
                                owned=owned,
                                stops=[
                                    (
                                        l.native_id,
                                        (l.observed or {}).get("status"),
                                        l.qty,
                                        D((l.observed or {}).get("filled", "0")),
                                    )
                                    for l in lots
                                ],
                                open_sells=[s["id"] for s in sells],
                                cancel_claims={
                                    a["stopId"] for a in attempts if a["action"] == "CANCEL_STOP"
                                },
                                close_claimed=False,
                            )
                            exit_cmd = await gateway.claim(
                                db, e, step, lots, session_twenty(first.astimezone(ET).date())
                            )
                            if exit_cmd:
                                projection.reconciliation_status = "EXIT_DISPATCH_UNKNOWN"
                            elif attempts:
                                projection.reconciliation_status = step.action
            # A due time grants no authority to cancel protection or sell.
            # Continue protecting newly corroborated fills even during review.
        # Never add another stop if an existing attempt is ambiguous or inactive.
        if any(a["action"] != day_gateway.PARENT for a in attempts) and not exit_cmd:
            return  # after first cancellation, new/additional protection needs fresh approval
        if not exit_cmd and any(
            l.state not in {"WORKING", "PARTIAL", "FILLED"}
            or (l.state != "FILLED" and l.native_id not in {r["id"] for r in sells})
            for l in lots
        ):
            return
        # Validate the entire batch before committing any send claims.
        if any(
            D(broker.amount(f["qty"])) != int(D(broker.amount(f["qty"]))) for f in buys.values()
        ):
            await incident(db, e, "STOP_FRACTIONAL_FILL_UNQUALIFIED")
            return
        for ref, f in sorted(buys.items()):
            if ref in existing:
                continue
            n = D(broker.amount(f["qty"]))
            if n <= 0 or n != int(n):
                await incident(db, e, "STOP_FRACTIONAL_FILL_UNQUALIFIED")
                return
            client_id = "stop-" + sha256((terms["account"] + ":" + ref).encode()).hexdigest()[:40]
            stop = terms | dict(
                role="STOP",
                price=terms["stopPrice"],
                qty=format(n, "f"),
                clientId=client_id,
                parentOrderId=obs["brokerId"],
                executionId=ref,
                fillPrice=broker.amount(f["price"]),
                fillTime=broker.stamp(f["transaction_time"]).isoformat(),
            )
            db.add(
                ProtectionLot(
                    id=client_id,
                    scope=e.scope,
                    account_id=terms["deskAccount"],
                    leg_id=leg_id,
                    execution_id=ref,
                    terms=stop,
                    qty=n,
                    state="UNKNOWN",
                )
            )
            send.append(stop)
    for stop in send:
        try:
            await observe_stop(stop["clientId"], await postfill.send(stop), sessions)
        except FAILURES:
            continue  # each distinct fill has its own durable claim
    if exit_cmd:
        try:
            await (day_gateway if day else gateway).dispatch(terms, exit_cmd, sessions)
        except FAILURES:
            async with sessions.begin() as db:
                e = await db.get(ManagedEntry, leg_id)
                await incident(db, e, "EXIT_DISPATCH_UNKNOWN")
