from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict


ParticipantType = Literal["EMPLOYEE", "EMPLOYER"]
PaycheckVerdict = Literal[
    "AWAITING_POSTING", "POSTING_MATCHED", "POSTING_DISCREPANCY", "NEEDS_EVIDENCE"
]


class FundItemOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    fund_id: str
    display_name: str
    asset_class: str
    min_increment: Decimal


class PlanMenuOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    plan_id: str
    funds: list[FundItemOut]


class ElectionOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    participant_type: ParticipantType
    fund_id: str
    fraction: Decimal
    effective_date: date | None = None


class PlanElectionsOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    plan_id: str
    elections: list[ElectionOut]


class PaycheckLineOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    participant_type: ParticipantType
    fund_id: str
    amount: Decimal
    finalized: bool


class PaycheckBatchOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    batch_ref: str
    payroll_total: Decimal | None = None
    verdict: PaycheckVerdict
    as_of_utc: datetime
    lines: list[PaycheckLineOut]


class PlanImportIn(BaseModel):
    batch_ref: str
    payroll_total: Decimal | None = None
    as_of_utc: datetime


class PlanComparisonOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    plan_id: str
    paths: list[dict]  # comparison paths


class PlanDecisionReceiptOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    decision_id: str
    status: str
    recorded_at: datetime
