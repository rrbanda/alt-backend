from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth, require_publisher
from app.database import get_db
from app.schemas.alerts import (
    AlertOut,
    BriefingIn,
    BriefingOut,
    NotificationPrefsIn,
    NotificationPrefsOut,
)
from app.services import alert_service

router = APIRouter(tags=["alerts_and_briefings"])


@router.get("/alerts", response_model=list[AlertOut])
async def list_alerts(
    user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
) -> list[AlertOut]:
    alerts = await alert_service.list_alerts(db, user.scope)
    return [
        AlertOut(
            id=a.id,
            alert_type=a.alert_type,
            severity=a.severity,  # type: ignore[arg-type]
            message=a.message,
            acknowledged_at=a.acknowledged_at,
            created_at=a.created_at,
        )
        for a in alerts
    ]


@router.post("/alerts/{alert_id}/acknowledge", response_model=AlertOut)
async def acknowledge_alert(
    alert_id: str, user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
) -> AlertOut:
    a = await alert_service.acknowledge_alert(db, alert_id, user.scope)
    return AlertOut(
        id=a.id,
        alert_type=a.alert_type,
        severity=a.severity,  # type: ignore[arg-type]
        message=a.message,
        acknowledged_at=a.acknowledged_at,
        created_at=a.created_at,
    )


@router.get("/notification-preferences", response_model=NotificationPrefsOut)
async def get_notification_prefs(user: User = Depends(require_auth)) -> NotificationPrefsOut:
    raise HTTPException(503, {"error": "NOTIFICATION_PREFERENCES_UNAVAILABLE"})


@router.put("/notification-preferences", response_model=NotificationPrefsOut)
async def update_notification_prefs(
    body: NotificationPrefsIn, user: User = Depends(require_auth)
) -> NotificationPrefsOut:
    raise HTTPException(503, {"error": "NOTIFICATION_PREFERENCES_UNAVAILABLE"})


@router.get("/briefings", response_model=list[BriefingOut])
async def list_briefings(
    user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
) -> list[BriefingOut]:
    briefings = await alert_service.list_briefings(db, user.scope)
    return [
        BriefingOut(
            id=b.id,
            title=b.title,
            body=b.body,
            published_at=b.published_at,
            publisher_id=b.publisher_id,
        )
        for b in briefings
    ]


@router.post("/briefings", response_model=BriefingOut, status_code=201)
async def publish_briefing(
    body: BriefingIn, user: User = Depends(require_publisher), db: AsyncSession = Depends(get_db)
) -> BriefingOut:
    b = await alert_service.publish_briefing(db, user.scope, body.title, body.body, user.id)
    return BriefingOut(
        id=b.id,
        title=b.title,
        body=b.body,
        published_at=b.published_at,
        publisher_id=b.publisher_id,
    )


@router.get("/briefings/{briefing_id}", response_model=BriefingOut)
async def get_briefing(
    briefing_id: str, user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
) -> BriefingOut:
    b = await alert_service.get_briefing(db, briefing_id, user.scope)
    return BriefingOut(
        id=b.id,
        title=b.title,
        body=b.body,
        published_at=b.published_at,
        publisher_id=b.publisher_id,
    )
