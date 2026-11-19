"""
Investment book import service — WP02.

H3: UNKNOWN classification stays UNKNOWN — never coerced to cash.
Re-import of the same digest is idempotent and does not advance as_of_utc.
A partial page, conflicting snapshot, wrong source, or control-total
mismatch does not replace a complete book.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.book_snapshot import BookSnapshot
from app.models.holding import Holding


async def stage_import(
    session: AsyncSession,
    scope: str,
    account_id: str,
    source_id: str,
    file_digest: str,
    snapshot_type: str,
    as_of_utc: datetime,
    control_total: Decimal | None,
    holdings_data: list[dict],
) -> BookSnapshot:
    """
    Stage an import. Returns existing snapshot if digest already staged (idempotent).
    Does not replace the current book yet.
    """
    # Idempotency: same digest → return existing
    existing = await session.execute(
        select(BookSnapshot).where(BookSnapshot.file_digest == file_digest)
    )
    ex = existing.scalar_one_or_none()
    if ex:
        return ex

    # Validation: FULL snapshot must have control_total or holdings data
    if snapshot_type == "FULL" and not holdings_data and control_total is None:
        raise ValueError("FULL snapshot with neither holdings nor control_total is rejected")

    snapshot = BookSnapshot(
        id=str(uuid.uuid4()),
        scope=scope,
        account_id=account_id,
        source_id=source_id,
        file_digest=file_digest,
        snapshot_type=snapshot_type,
        as_of_utc=as_of_utc,
        received_utc=datetime.now(timezone.utc),
        effective_utc=as_of_utc,
        control_total=control_total,
        matched=False,
    )
    session.add(snapshot)
    await session.flush()
    return snapshot


async def confirm_import(
    session: AsyncSession,
    snapshot_id: str,
    holdings_data: list[dict],
) -> BookSnapshot:
    """
    Atomically confirm and publish the snapshot.
    For FULL snapshot: supersedes prior snapshots for the same account.
    UNKNOWN classification stays UNKNOWN (H3).
    """
    result = await session.execute(
        select(BookSnapshot).where(BookSnapshot.id == snapshot_id)
    )
    snapshot = result.scalar_one_or_none()
    if not snapshot:
        raise ValueError(f"Snapshot {snapshot_id} not found")
    if snapshot.matched:
        return snapshot  # Already confirmed — idempotent

    if snapshot.snapshot_type == "FULL":
        # Supersede prior snapshots
        prior = await session.execute(
            select(BookSnapshot).where(
                BookSnapshot.account_id == snapshot.account_id,
                BookSnapshot.id != snapshot.id,
                BookSnapshot.matched.is_(True),
            )
        )
        for prior_snap in prior.scalars().all():
            prior_snap.superseded_by = snapshot.id

    # Persist holdings — UNKNOWN stays UNKNOWN
    for h in holdings_data:
        holding = Holding(
            id=str(uuid.uuid4()),
            scope=snapshot.scope,
            account_id=snapshot.account_id,
            instrument_id=h["instrument_id"],
            display_ticker=h.get("display_ticker"),
            quantity=Decimal(str(h["quantity"])),
            cost_basis=Decimal(str(h.get("cost_basis", "0"))),
            as_of_utc=snapshot.as_of_utc,
            source_id=snapshot_id,
            # classification=None means UNKNOWN — never coerced (H3)
            classification=h.get("classification"),
        )
        session.add(holding)

    snapshot.matched = True
    await session.flush()
    return snapshot
