"""AR-002/003: committed action followed by one scoped Alpaca write outside the DB lock."""

import json
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.brokers import auction
from app.config import settings
from app.models.protection import AuctionAttempt, ManagedEntry
from app.services import ticket_service as ts
from app.services.grant_budget import timed_scope_blocker


def qualified_window(entry, session_close):
    """Independent, session-specific E04 capability release; no owner trading authority."""
    key = settings.PAPER_CLS_REVIEW_PUBLIC_KEY
    if not settings.PAPER_CLS_RELEASE_FILE or not key:
        return None
    try:
        if settings.ENVIRONMENT != "paper" or bytes.fromhex(key) == bytes.fromhex(
            settings.STRATEGY_GRANT_PUBLIC_KEY
        ):
            return None
        with Path(settings.PAPER_CLS_RELEASE_FILE).open("rb") as fp:
            raw = fp.read(16385)
        if len(raw) > 16384:
            return None
        packet = json.loads(raw)
        body = packet["terms"]
        canonical = rfc8785.dumps(body)
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(key)).verify(
            bytes.fromhex(packet["signature"]), canonical
        )
        required = dict(
            profile="ALPACA_PAPER_US_EQUITY_CLS_V1",
            scope=entry.scope,
            account=entry.terms["account"],
            asset=entry.terms["asset"],
            symbol=entry.terms["symbol"],
        )
        if (
            any(body[k] != v for k, v in required.items())
            or not isinstance(body["evidenceRef"], str)
            or not body["evidenceRef"].strip()
        ):
            return None
        close, start, end = [
            datetime.fromisoformat(body[k]) for k in ("sessionClose", "start", "cutoff")
        ]
        from app.services.timed_exit_review import ET

        if (
            any(t.utcoffset() is None for t in (close, start, end))
            or close != session_close
            or start.astimezone(ET).date() != close.astimezone(ET).date()
            or not start < end < close
        ):
            return None
        return start, end, sha256(canonical).hexdigest()
    except (OSError, KeyError, TypeError, ValueError, InvalidSignature):
        return None


async def history(db, leg_id):
    return [
        r.terms
        for r in (
            await db.scalars(select(AuctionAttempt).where(AuctionAttempt.leg_id == leg_id))
        ).all()
    ]


async def claim(db, e, step, stops, close):
    if step.action not in {"CANCEL_STOP", "SUBMIT_CLS"}:
        return None
    window = qualified_window(e, close)
    now = datetime.now(UTC)
    if not window or not window[0] <= now < window[1] < close:
        return None
    role = "cls" if step.action == "SUBMIT_CLS" else "cancel"
    # Never include quantity or an observation timestamp in the retry identity.
    key = (
        role
        + "-"
        + sha256(f"{e.scope}:{e.leg_id}:{step.stop_id or 'close'}".encode()).hexdigest()[:39]
    )
    cmd = dict(
        id=key,
        action=step.action,
        units=step.units,
        leg=e.leg_id,
        grant=e.terms["grantDigest"],
        release=window[2],
        close=close.isoformat(),
        deadline=window[1].isoformat(),
    )
    if step.stop_id:
        lot = next(row for row in stops if row.native_id == step.stop_id)
        cmd.update(stopId=lot.native_id, stopTerms=lot.terms)
    added = await db.scalar(
        insert(AuctionAttempt)
        .values(id=key, leg_id=e.leg_id, terms=cmd)
        .on_conflict_do_nothing(index_elements=["id"])
        .returning(AuctionAttempt.id)
    )
    return cmd if added else None


async def dispatch(entry_terms, cmd, sessions):
    """Only called by the transaction that inserted the claim after its commit."""

    async def prewrite():
        async with sessions.begin() as db:
            e = await db.get(ManagedEntry, cmd["leg"], with_for_update=True)
            claim = await db.get(AuctionAttempt, cmd["id"])
            if (
                not claim
                or claim.terms != cmd
                or not e
                or e.scope != settings.gate_scope
                or e.terms != entry_terms
                or cmd["grant"] != entry_terms["grantDigest"]
            ):
                raise ValueError("Exit claim mismatch")
            ticket = await ts.get_ticket(db, entry_terms["ticketId"], e.scope)
            legs = await ts.get_ticket_legs(db, ticket.id, e.scope)
            window = qualified_window(e, datetime.fromisoformat(cmd["close"]))
            if (
                len(legs) != 1
                or legs[0].id != e.leg_id
                or not window
                or window[2] != cmd["release"]
                or await timed_scope_blocker(db, ticket, legs[0], e.terms) is not None
                or not window[0]
                <= datetime.now(UTC)
                < min(window[1], datetime.fromisoformat(cmd["deadline"]))
            ):
                raise ValueError("Current timed exit authority or qualified cutoff missing")

    await auction.write(entry_terms, cmd, prewrite=prewrite)
