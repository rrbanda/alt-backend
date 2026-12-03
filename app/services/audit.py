"""
Audit chain writer and verifier.

be-audit: lock the scoped chain head, hash the RFC 8785 canonical envelope once,
append and advance the head inside the caller's transaction. Never commit on
behalf of another operation. Use stored timestamp at verify time, not a newly
generated one (C4).
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Any

import rfc8785
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import AuditChainHead, AuditEvent


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _build_envelope(
    *,
    version: int,
    scope: str,
    sequence: int,
    event_id: str,
    timestamp_utc: datetime,
    actor: str,
    event_type: str,
    causal_refs: list[str],
    prev_hash: str,
    payload_redacted: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "v": version,
        "scope": scope,
        "sequence": sequence,
        "event_id": event_id,
        "timestamp_utc": timestamp_utc.isoformat(),
        "actor": actor,
        "event_type": event_type,
        "causal_refs": causal_refs,
        "prev_hash": prev_hash,
        "payload": payload_redacted or {},
    }


def _hash_envelope(envelope: dict[str, Any]) -> str:
    canonical = rfc8785.dumps(envelope)
    return hashlib.sha256(canonical).hexdigest()


async def append_audit_event(
    session: AsyncSession,
    *,
    scope: str,
    actor: str,
    event_type: str,
    causal_refs: list[str] | None = None,
    payload_redacted: dict[str, Any] | None = None,
    envelope_version: int = 1,
) -> AuditEvent:
    """
    Append one event to the scope chain. Must be called inside the caller's
    transaction after business locks. Never commits the session.

    Locks the chain head row for update to prevent concurrent head advancement.
    A rolled-back append does not advance the head.
    """
    # SELECT FOR UPDATE cannot lock an absent first row. The unique index
    # serializes two first writers; do not race an ordinary INSERT.
    await session.execute(
        insert(AuditChainHead)
        .values(
            scope=scope,
            latest_sequence=0,
            latest_hash="GENESIS",
            updated_at=_now_utc(),
        )
        .on_conflict_do_nothing(index_elements=["scope"])
    )
    result = await session.execute(
        select(AuditChainHead).where(AuditChainHead.scope == scope).with_for_update()
    )
    head = result.scalar_one()

    next_seq = head.latest_sequence + 1
    prev_hash = head.latest_hash
    event_id = str(uuid.uuid4())
    timestamp_utc = _now_utc()

    envelope = _build_envelope(
        version=envelope_version,
        scope=scope,
        sequence=next_seq,
        event_id=event_id,
        timestamp_utc=timestamp_utc,
        actor=actor,
        event_type=event_type,
        causal_refs=causal_refs or [],
        prev_hash=prev_hash,
        payload_redacted=payload_redacted,
    )
    event_hash = _hash_envelope(envelope)

    event = AuditEvent(
        scope=scope,
        sequence=next_seq,
        event_id=event_id,
        timestamp_utc=timestamp_utc,
        actor=actor,
        event_type=event_type,
        causal_refs=json.dumps(causal_refs or []),
        prev_hash=prev_hash,
        payload_redacted=json.dumps(payload_redacted) if payload_redacted else None,
        event_hash=event_hash,
        envelope_version=envelope_version,
    )
    session.add(event)

    # Advance head — flush assigns PK but commit stays with caller
    head.latest_sequence = next_seq
    head.latest_hash = event_hash
    head.latest_event_id = event_id
    head.updated_at = timestamp_utc
    await session.flush()

    return event


async def verify_chain_range(
    session: AsyncSession,
    *,
    scope: str,
    from_sequence: int = 1,
    to_sequence: int | None = None,
) -> tuple[bool, str]:
    """
    Verify the hash chain from from_sequence to to_sequence (inclusive).
    Uses stored timestamps — never regenerates time (C4).
    Returns (ok, detail).
    """
    q = (
        select(AuditEvent)
        .where(AuditEvent.scope == scope)
        .where(AuditEvent.sequence >= from_sequence)
        .order_by(AuditEvent.sequence)
    )
    if to_sequence is not None:
        q = q.where(AuditEvent.sequence <= to_sequence)

    result = await session.execute(q)
    events = list(result.scalars().all())

    if not events:
        return False, f"No events found in scope {scope!r} from seq {from_sequence}"

    head = await session.scalar(select(AuditChainHead).where(AuditChainHead.scope == scope))
    if (
        not head
        or from_sequence < 1
        or events[-1].sequence != (head.latest_sequence if to_sequence is None else to_sequence)
    ):
        return False, "Incomplete audit range"
    expected_prev = (
        "GENESIS"
        if from_sequence == 1
        else await session.scalar(
            select(AuditEvent.event_hash).where(
                AuditEvent.scope == scope, AuditEvent.sequence == from_sequence - 1
            )
        )
    )
    if not expected_prev:
        return False, "Missing previous event"

    for sequence, evt in enumerate(events, start=from_sequence):
        if evt.sequence != sequence:
            return False, "Missing audit event"
        if expected_prev is not None and evt.prev_hash != expected_prev:
            return (
                False,
                f"Chain break at scope={scope!r} seq={evt.sequence}: "
                f"expected prev_hash={expected_prev!r} got {evt.prev_hash!r}",
            )

        causal_refs: list[str] = json.loads(evt.causal_refs or "[]")
        payload_redacted: dict[str, Any] = (
            json.loads(evt.payload_redacted) if evt.payload_redacted else {}
        )

        envelope = _build_envelope(
            version=evt.envelope_version,
            scope=evt.scope,
            sequence=evt.sequence,
            event_id=evt.event_id,
            timestamp_utc=evt.timestamp_utc,
            actor=evt.actor,
            event_type=evt.event_type,
            causal_refs=causal_refs,
            prev_hash=evt.prev_hash,
            payload_redacted=payload_redacted,
        )
        recomputed = _hash_envelope(envelope)
        if recomputed != evt.event_hash:
            return (
                False,
                f"Hash mismatch at scope={scope!r} seq={evt.sequence}: "
                f"stored={evt.event_hash!r} recomputed={recomputed!r}",
            )
        expected_prev = evt.event_hash

    if events[-1].sequence == head.latest_sequence and expected_prev != head.latest_hash:
        return False, "Audit head mismatch"
    return True, f"Chain verified: {len(events)} event(s) in scope {scope!r}"
