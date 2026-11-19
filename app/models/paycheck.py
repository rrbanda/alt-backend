from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

_NUMERIC = Numeric(38, 18)


class PaycheckBatch(Base):
    __tablename__ = "paycheck_batches"
    __table_args__ = (
        CheckConstraint(
            "verdict IN ('AWAITING_POSTING','POSTING_MATCHED','POSTING_DISCREPANCY','NEEDS_EVIDENCE')",
            name="ck_paycheck_verdict",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    plan_id: Mapped[str] = mapped_column(
        ForeignKey("employer_plans.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    batch_ref: Mapped[str] = mapped_column(String(256), nullable=False)
    payroll_total: Mapped[object | None] = mapped_column(_NUMERIC, nullable=True)  # unit: USD
    source_completeness: Mapped[str] = mapped_column(String(32), nullable=False, default="PARTIAL")
    verdict: Mapped[str] = mapped_column(String(32), nullable=False, default="NEEDS_EVIDENCE")
    as_of_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class PaycheckLine(Base):
    __tablename__ = "paycheck_lines"
    __table_args__ = (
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
    amount: Mapped[object] = mapped_column(_NUMERIC, nullable=False)  # unit: USD
    finalized: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
