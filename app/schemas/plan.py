from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict


InstructionType = Literal["ORDER", "MANUAL_INSTRUCTION", "EXCHANGE"]
LegSide = Literal["BUY", "SELL", "EXCHANGE"]
TaxImpact = Literal["NONE", "GAIN", "LOSS", "UNKNOWN"]
PlanStatus = Literal["DRAFT", "ACCEPTED", "SUPERSEDED", "EXPIRED"]
ReceiptStatus = Literal["AWAITING_EVIDENCE", "STATEMENT_SUPPORTED", "DISCREPANCY", "PARTIAL"]


class MandateIn(BaseModel):
    targets: dict[str, Decimal]  # asset_class → fraction, must sum to 1
    drift_threshold_pct: Decimal  # percentage points, stored as-is (C2)
    confirmed_by: str


class MandateOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    scope: str
    revision: int
    targets: dict[str, Decimal]
    drift_threshold_pct: Decimal
    confirmed_at: datetime
    confirmed_by: str


class RebalanceLegOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    account_id: str
    account_type: str
    fund_id: str | None = None
    instrument_id: str | None = None
    side: LegSide
    amount: Decimal
    instruction_type: InstructionType
    tax_impact: TaxImpact


class RebalancePlanOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    scope: str
    mandate_revision: int
    snapshot_id: str
    config_hash: str
    status: PlanStatus
    created_at: datetime
    feasible: bool
    infeasibility_reason: str | None = None
    legs: list[RebalanceLegOut]


class PlanReceiptOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    id: str
    plan_id: str
    status: ReceiptStatus
    evidence_ref: str | None = None
    recorded_at: datetime


class ObserveManualIn(BaseModel):
    evidence_ref: str
    note: str | None = None


class AuthorizePlanIn(BaseModel):
    confirmed_by: str
