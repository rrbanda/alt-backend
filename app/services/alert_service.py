"""Alert and briefing service — WP07."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.alert import Alert
from app.models.briefing import Briefing


async def list_alerts(session: AsyncSession, scope: str) -> list[Alert]:
    result = await session.execute(
        select(Alert).where(Alert.scope == scope).order_by(Alert.created_at.desc())
    )
    return list(result.scalars().all())


async def acknowledge_alert(session: AsyncSession, alert_id: str, scope: str) -> Alert:
    result = await session.execute(select(Alert).where(Alert.id == alert_id, Alert.scope == scope))
    alert = result.scalar_one_or_none()
    if not alert:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail={"error": "ALERT_NOT_FOUND"})
    alert.acknowledged_at = datetime.now(timezone.utc)
    await session.flush()
    return alert


async def list_briefings(session: AsyncSession, scope: str) -> list[Briefing]:
    result = await session.execute(
        select(Briefing).where(Briefing.scope == scope).order_by(Briefing.published_at.desc())
    )
    return list(result.scalars().all())


async def publish_briefing(
    session: AsyncSession, scope: str, title: str, body: str, publisher_id: str
) -> Briefing:
    b = Briefing(
        id=str(uuid.uuid4()),
        scope=scope,
        title=title,
        body=body,
        published_at=datetime.now(timezone.utc),
        publisher_id=publisher_id,
    )
    session.add(b)
    await session.flush()
    return b


async def get_briefing(session: AsyncSession, briefing_id: str, scope: str) -> Briefing:
    result = await session.execute(select(Briefing).where(Briefing.id == briefing_id, Briefing.scope == scope))
    b = result.scalar_one_or_none()
    if not b:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail={"error": "BRIEFING_NOT_FOUND"})
    return b
