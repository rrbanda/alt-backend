from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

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
    provider_accepted: bool
    source_code: str | None
    evidence_ref: str | None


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


Ref = Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]
Source = Annotated[str, Field(min_length=1, max_length=128, pattern=r"\S")]
Usd = Annotated[Decimal, Field(ge=0, lt=10**20, max_digits=38, decimal_places=18)]


class Posting(BaseModel):
    """Internal normalized evidence; never use as an HTTP request body."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    activity_ref: Ref | None
    participant_type: ParticipantType
    source_code: Source | None
    activity_kind: Literal["CONTRIBUTION", "TRANSFER", "EXCHANGE", "REINVESTMENT"] | None
    fund_id: Source
    amount: Usd
    finalized: bool


class PayrollObservation(BaseModel):
    """One full replacement image from trusted ingest, never a delta."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    batch_ref: Ref  # Stable provider batch, scoped to a plan and employee source
    revision: int = Field(ge=1)
    payroll_total: Usd | None
    payroll_date: date | None
    as_of_utc: AwareDatetime
    source_code: Source | None
    evidence_ref: Ref | None
    evidence_kind: Literal["PROVIDER_DOCUMENT", "PROVIDER_FEED", "USER_ENTERED"] | None
    source_completeness: Literal["COMPLETE", "PARTIAL", "UNKNOWN"]
    lines: tuple[Posting, ...]


class ComparisonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    snapshotId: Ref
    targetWeights: dict[
        Source, Annotated[str, Field(pattern=r"^(0(\.[0-9]{1,18})?|1(\.0{1,18})?)$")]
    ]
    menuEvidenceRef: Ref
    electionEvidenceRef: Ref | None = None
    expectedEmployeeDepositUsd: (
        Annotated[str, Field(pattern=r"^(0|[1-9][0-9]{0,19})(\.[0-9]{1,18})?$")] | None
    ) = None
    depositCount: int | None = Field(None, ge=1, strict=True)
    assumptions: list[str]

    @field_validator("targetWeights")
    @classmethod
    def normalized_target(cls, value: dict[str, str]) -> dict[str, str]:
        from fractions import Fraction

        if sum(Fraction(v) for v in value.values()) != 1:
            raise ValueError("Target weights must sum to one.")
        return value


class PlanComparisonOut(BaseModel):
    model_config = ConfigDict(frozen=True)
    comparisonId: str
    revision: int
    snapshotId: str
    observedAt: datetime
    assumptions: list[str]
    currentUsd: dict[str, str]
    targetUsd: dict[str, str]
    differenceUsd: dict[str, str]  # target minus current; not an exchange instruction
    options: list[dict[str, object]]
    missingEvidence: list[str]
