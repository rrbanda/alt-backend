"""AR-002/003: one irrevocable DAY dispatch claim per originating leg and action."""

from datetime import UTC, datetime
from decimal import Decimal
import json
from pathlib import Path

import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.brokers import auction
from app.config import settings
from app.models.protection import AuctionAttempt, EntryRelease, ManagedEntry
from app.models.strategy_agent import AgentRun, Evaluation
from app.research.decisions import digest
from app.services import day_execution, ticket_service as ts
from app.services.grant_budget import verify_charge

CLOSE = "CLOSE_VERIFIED_REMAINDER"
PARENT = "CANCEL_OWN_PARENT"
STOP = "CANCEL_STOP"


async def qualified_day_endorsement(db, entry, ticket, activation):
    """Two distinct signatures, exact ticket and session; neither qualifies a strategy."""
    if settings.ENVIRONMENT != "paper" or ticket.mode != "PAPER":
        return None
    return await _checked_endorsement(db, entry, ticket, activation)


async def _checked_endorsement(db, entry, ticket, activation):
    from app.services.strategy_agent import VERSION
    from app.research.day_breakout import VERSION as RULES

    if (
        ticket.strategy_version not in {VERSION, RULES}
        or not settings.PAPER_DAY_RELEASE_FILE
        or not settings.PAPER_DAY_REVIEW_PUBLIC_KEY
    ):
        return None
    t = entry.terms
    c = t["dayCandidate"]
    frozen = await db.get(EntryRelease, ticket.id)
    if ticket.strategy_version == RULES:
        run = await db.get(AgentRun, c["runId"])
        handoff = (
            (run.baseline.get("rulesHandoffs") or {}).get(c["signalId"])
            if (
                run
                and run.activation == activation.id
                and run.revision == activation.revision
                and run.scope == entry.scope
                and run.baseline.get("selectionVersion") == RULES
                and ticket.signal_id == c["signalId"]
            )
            else None
        )
    else:
        handoff = await db.scalar(
            select(Evaluation.day_handoff)
            .join(AgentRun, AgentRun.id == Evaluation.run)
            .where(
                AgentRun.id == c["runId"],
                AgentRun.activation == activation.id,
                AgentRun.revision == activation.revision,
                AgentRun.scope == entry.scope,
                Evaluation.signal == c["signalId"],
                Evaluation.status == "ACCEPTED",
                Evaluation.reason == "ISSUER_EVENT_SUPPORTED",
            )
        )
    if (
        not frozen
        or frozen.revoked
        or not ticket.qualification_digest
        or not frozen.qualification_trial_id
        or frozen.manifest_digest != ticket.manifest_digest
        or (handoff or {}).get("terms") != c
    ):
        return None
    exact = dict(
        profile="ALPACA_PAPER_DAY_EXIT_V1",
        scope=entry.scope,
        strategyVersion=ticket.strategy_version,
        ticket=ticket.id,
        leg=entry.leg_id,
        owner=t["owner"],
        account=t["account"],
        asset=t["asset"],
        units=t["qty"],
        termsDigest=c["termsDigest"],
        grant=t["grantDigest"],
        manifest=t["manifestDigest"],
        study=ticket.qualification_digest,
        sessionClose=c["sessionClose"],
        procedure="CANCEL_OWN_PARENT_CANCEL_OWN_STOPS_MARKET_DAY_REMAINDER",
    )
    try:
        with Path(settings.PAPER_DAY_RELEASE_FILE).open("rb") as stream:
            raw = stream.read(16385)
        if len(raw) > 16384:
            return None
        if activation.requested_limits.get("entryApproval") == "DAY_SESSION_AUTO_V1":
            from datetime import date
            from app.research import day_breakout
            from app.services.activations import grant_state

            now = datetime.now(UTC)
            session = activation.requested_limits["sessionDate"]
            window = day_breakout.windows(date.fromisoformat(session))
            if (
                ticket.strategy_version != RULES
                or not window
                or not window[-1][0] <= now < window[-1][1]
                or window[-1][1] != datetime.fromisoformat(c["sessionClose"])
                or activation.signed_grant["digest"] != exact["grant"]
                or grant_state(activation, now) != "QUALIFICATION_REQUIRED"
            ):
                return None
            # Owner's signature is over the session grant, verified above and
            # bound to the immutable charge. Reviewer signs a separate E04 scope.
            packet = json.loads(raw)
            body = packet["terms"]
            expected = {
                k: exact[k]
                for k in (
                    "scope",
                    "strategyVersion",
                    "owner",
                    "account",
                    "asset",
                    "grant",
                    "study",
                    "sessionClose",
                    "procedure",
                )
            }
            expected.update(
                profile="DAY_SESSION_BROKER_RELEASE_V1",
                sessionDate=session,
                protectionPolicy="POST_FILL_GTC_V1",
                entryPolicy=day_execution.PROFILE,
            )
            if (
                body != expected | dict(evidenceRef=body["evidenceRef"])
                or not isinstance(body["evidenceRef"], str)
                or not body["evidenceRef"].strip()
            ):
                return None
            reviewer = bytes.fromhex(settings.PAPER_DAY_REVIEW_PUBLIC_KEY)
            if reviewer == bytes.fromhex(settings.STRATEGY_GRANT_PUBLIC_KEY):
                return None
            Ed25519PublicKey.from_public_bytes(reviewer).verify(
                bytes.fromhex(packet["reviewer"]), rfc8785.dumps(["session-reviewer", body])
            )
            return digest(body)
        return endorsements(json.loads(raw), exact, datetime.now(UTC))
    except (OSError, ValueError, TypeError, KeyError, InvalidSignature):
        return None


def endorsements(packet, exact, now):
    b = packet["terms"]
    if (
        b
        != exact
        | dict(evidenceRef=b["evidenceRef"], startsAt=b["startsAt"], expiresAt=b["expiresAt"])
        or not isinstance(b["evidenceRef"], str)
        or not b["evidenceRef"].strip()
        or not datetime.fromisoformat(b["startsAt"])
        <= now
        < datetime.fromisoformat(b["expiresAt"])
        <= datetime.fromisoformat(b["sessionClose"])
    ):
        return None
    reviewer, owner = map(
        bytes.fromhex, [settings.PAPER_DAY_REVIEW_PUBLIC_KEY, settings.STRATEGY_GRANT_PUBLIC_KEY]
    )
    if reviewer == owner:
        return None
    for role, key in [("reviewer", reviewer), ("owner", owner)]:
        Ed25519PublicKey.from_public_bytes(key).verify(
            bytes.fromhex(packet[role]), rfc8785.dumps([role, b])
        )
    return digest(b)


async def authorized_release(db, entry):
    t = entry.terms
    try:
        ticket = await ts.get_ticket(db, t["ticketId"], entry.scope)
        legs = await ts.get_ticket_legs(db, ticket.id, entry.scope)
        if (
            len(legs) != 1
            or ticket.status != "AUTHORIZED"
            or ticket.manifest_digest != t["manifestDigest"]
            or ticket.instrument_id != t["asset"]
            or legs[0].id != entry.leg_id
            or legs[0].account_id != t["deskAccount"]
            or legs[0].broker_account_ref != t["account"]
            or legs[0].quantity != Decimal(t["qty"])
        ):
            return None
        a = await verify_charge(db, ticket, legs[0])
        if not a or a.actor != t["owner"] or a.signed_grant["digest"] != t["grantDigest"]:
            return None
        return await qualified_day_endorsement(db, entry, ticket, a)
    except HTTPException:
        return None


def bound(entry):
    t = entry.terms
    c = t["dayCandidate"]
    return (
        c["profile"] == day_execution.PROFILE
        and c["termsDigest"] == digest({k: v for k, v in c.items() if k != "termsDigest"})
        and t["mode"] == "PAPER"
        and t["role"] == "ENTRY"
        and t["clientId"] == entry.leg_id
        and c["instrumentId"] == t["asset"]
        and c["symbol"] == t["symbol"]
        and Decimal(c["limitUsd"]) == Decimal(t["price"])
        and Decimal(c["stopUsd"]) == Decimal(t["stopPrice"])
        and datetime.fromisoformat(t["expiresAt"]) <= datetime.fromisoformat(c["entryExpiresAt"])
    )


async def plan(db, entry, attempts, parent, owned, lots, sells, fills):
    c = entry.terms["dayCandidate"]
    if not bound(entry) or any(a.get("dayTerms") != c["termsDigest"] for a in attempts):
        return "FREEZE_DAY_BINDING", None
    release = await authorized_release(db, entry)
    if any(a["release"] != release for a in attempts):
        release = None
    action, arg = day_execution.lifecycle(
        candidate=c,
        now=datetime.now(UTC),
        parent=parent["status"],
        filled=Decimal(parent["filled"]),
        owned=owned,
        stops=[
            (
                l.native_id,
                (l.observed or {}).get("status"),
                l.qty,
                Decimal((l.observed or {}).get("filled", "0")),
            )
            for l in lots
        ],
        open_sells=[s["id"] for s in sells],
        cancel_claims={a["stopId"] for a in attempts if a["action"] == STOP},
        parent_cancel_claimed=any(a["action"] == PARENT for a in attempts),
        closing_sell_claimed=any(a["action"] == CLOSE for a in attempts),
        authority=bool(release),
    )
    if action not in {PARENT, STOP, CLOSE}:
        return action, None
    key = "day-" + digest([entry.scope, entry.leg_id, action, arg if action == STOP else None])[:40]
    cmd = dict(
        id=key,
        action=action,
        leg=entry.leg_id,
        dayTerms=c["termsDigest"],
        grant=entry.terms["grantDigest"],
        release=release,
        parentId=parent["brokerId"],
        close=c["sessionClose"],
        units=arg if action == CLOSE else 0,
        fillEvidence=auction.fill_digest(entry.terms, fills),
        owned=str(owned),
        openSells=sorted(s["id"] for s in sells),
        stopEvidence=[
            dict(
                terms=l.terms,
                brokerId=l.native_id,
                status=l.observed["status"],
                filled=l.observed["filled"],
            )
            for l in lots
            if l.observed
        ]
        if action != PARENT
        else [],
    )
    if action == STOP:
        lot = next(l for l in lots if l.native_id == arg)
        cmd.update(stopId=arg, stopTerms=lot.terms)
    added = await db.scalar(
        insert(AuctionAttempt)
        .values(id=key, leg_id=entry.leg_id, terms=cmd)
        .on_conflict_do_nothing(index_elements=["id"])
        .returning(AuctionAttempt.id)
    )
    return "DAY_DISPATCH_UNKNOWN", cmd if added else None


async def dispatch(terms, cmd, sessions):
    async def prewrite():
        async with sessions.begin() as db:
            e = await db.get(ManagedEntry, cmd["leg"], with_for_update=True)
            attempt = await db.get(AuctionAttempt, cmd["id"])
            if (
                not e
                or e.scope != settings.gate_scope
                or e.terms != terms
                or not bound(e)
                or not attempt
                or attempt.leg_id != e.leg_id
                or attempt.terms != cmd
                or not cmd["release"]
                or cmd["release"] != await authorized_release(db, e)
            ):
                raise ValueError("DAY claim or authority changed")
            c = terms["dayCandidate"]
            threshold = c["entryExpiresAt"] if cmd["action"] == PARENT else c["exitTargetAt"]
            if (
                not datetime.fromisoformat(threshold)
                <= datetime.now(UTC)
                < datetime.fromisoformat(c["sessionClose"])
            ):
                raise ValueError("DAY dispatch outside same session")

    await auction.write(terms, cmd, prewrite=prewrite)
