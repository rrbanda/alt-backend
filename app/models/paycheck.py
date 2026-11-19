from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Numeric,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

_NUMERIC = Numeric(38, 18)


class PaycheckBatch(Base):
    __tablename__ = "paycheck_batches"
    __table_args__ = (
        UniqueConstraint(
            "plan_id", "batch_ref", "source_code", "revision", name="uq_paycheck_revision"
        ),
        CheckConstraint(
            "verdict IN ('AWAITING_POSTING','POSTING_MATCHED',"
            "'POSTING_DISCREPANCY','NEEDS_EVIDENCE')",
            name="ck_paycheck_verdict",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    plan_id: Mapped[str] = mapped_column(
        ForeignKey("employer_plans.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    batch_ref: Mapped[str] = mapped_column(String(256), nullable=False)
    payroll_total: Mapped[Decimal | None] = mapped_column(_NUMERIC, nullable=True)  # employee USD
    source_completeness: Mapped[str] = mapped_column(String(32), nullable=False, default="PARTIAL")
    verdict: Mapped[str] = mapped_column(String(32), nullable=False, default="NEEDS_EVIDENCE")
    as_of_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    payroll_date: Mapped[date | None]
    revision: Mapped[int | None]
    prior_receipt_id: Mapped[str | None] = mapped_column(ForeignKey("paycheck_batches.id"))
    source_code: Mapped[str | None] = mapped_column(String(128))
    evidence_kind: Mapped[str | None] = mapped_column(String(32))
    evidence_ref: Mapped[str | None] = mapped_column(String(256))
    input_digest: Mapped[str | None] = mapped_column(String(64))
    election_ref: Mapped[str | None] = mapped_column(String(256))
    reason_code: Mapped[str | None] = mapped_column(String(64))
    expected_usd: Mapped[dict[str, str] | None] = mapped_column(JSON)
    observed_usd: Mapped[dict[str, str] | None] = mapped_column(JSON)


class PaycheckLine(Base):
    __tablename__ = "paycheck_lines"
    __table_args__ = (
        UniqueConstraint("batch_id", "activity_ref", name="uq_batch_activity"),
        CheckConstraint(
            "participant_type IN ('EMPLOYEE', 'EMPLOYER')", name="ck_paycheck_line_participant"
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    batch_id: Mapped[str] = mapped_column(
        ForeignKey("paycheck_batches.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    participant_type: Mapped[str] = mapped_column(String(16), nullable=False)
    fund_id: Mapped[str] = mapped_column(String(128), nullable=False)
    amount: Mapped[Decimal] = mapped_column(_NUMERIC, nullable=False)  # unit: USD
    finalized: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    activity_ref: Mapped[str | None] = mapped_column(String(256))
    source_code: Mapped[str | None] = mapped_column(String(128))
    activity_kind: Mapped[str | None] = mapped_column(String(32))
