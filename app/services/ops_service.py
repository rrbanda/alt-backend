"""Operations service — WP08: diagnostics, reconciliation, settlement."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.reconciliation import Reconciliation
from app.models.settlement import Settlement


def get_diagnostics() -> list[dict]:
    return [
        {
            "component": "database",
            "status": "UNAVAILABLE",
            "detail": "No current probe",
            "checked_at": datetime.now(UTC).isoformat(),
        },
        {
            "component": "redis",
            "status": "UNAVAILABLE",
            "detail": "No current probe",
            "checked_at": datetime.now(UTC).isoformat(),
        },
        {
            "component": "broker_paper",
            "status": "UNAVAILABLE",
            "detail": "E04 required",
            "checked_at": datetime.now(UTC).isoformat(),
        },
    ]


async def list_reconciliations(session: AsyncSession, scope: str) -> list[Reconciliation]:
    result = await session.execute(
        select(Reconciliation)
        .where(Reconciliation.scope == scope)
        .order_by(Reconciliation.started_at.desc())
    )
    return list(result.scalars().all())


async def request_reconciliation(
    session: AsyncSession, scope: str, account_id: str | None, note: str | None
) -> Reconciliation:
    r = Reconciliation(
        id=str(uuid.uuid4()),
        scope=scope,
        account_id=account_id,
        status="PENDING",
        started_at=datetime.now(UTC),
    )
    session.add(r)
    await session.flush()
    return r


async def get_reconciliation(session: AsyncSession, rec_id: str, scope: str) -> Reconciliation:
    result = await session.execute(
        select(Reconciliation).where(Reconciliation.id == rec_id, Reconciliation.scope == scope)
    )
    r = result.scalar_one_or_none()
    if not r:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail={"error": "RECONCILIATION_NOT_FOUND"})
    return r


async def list_settlements(session: AsyncSession, scope: str) -> list[Settlement]:
    result = await session.execute(
        select(Settlement).where(Settlement.scope == scope).order_by(Settlement.settle_date.desc())
    )
    return list(result.scalars().all())
