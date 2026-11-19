from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict


AlertSeverity = Literal["INFO", "WARNING", "CRITICAL"]


class AlertOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    alert_type: str
    severity: AlertSeverity
    message: str
    acknowledged_at: datetime | None = None
    created_at: datetime


class BriefingOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    title: str
    body: str
    published_at: datetime
    publisher_id: str


class BriefingIn(BaseModel):
    title: str
    body: str


class NotificationPrefsOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    scope: str
    email_enabled: bool
    alert_types: list[str]


class NotificationPrefsIn(BaseModel):
    email_enabled: bool
    alert_types: list[str]
