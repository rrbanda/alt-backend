from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict


class DiagnosticOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    component: str
    status: Literal["OK", "DEGRADED", "UNAVAILABLE"]
    detail: str | None = None
    checked_at: datetime


class ReconciliationOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    scope: str
    account_id: str | None = None
    status: Literal["PENDING", "RUNNING", "COMPLETED", "FAILED"]
    started_at: datetime
    completed_at: datetime | None = None
    result: str | None = None


class RequestReconciliationIn(BaseModel):
    account_id: str | None = None
    note: str | None = None


class SettlementOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    scope: str
    account_id: str
    instrument_id: str
    quantity: Decimal
    settle_date: date
    status: Literal["PENDING", "SETTLED", "FAILED", "DISPUTED"]
