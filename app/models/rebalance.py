from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, CheckConstraint, DateTime, ForeignKey, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

_NUMERIC = Numeric(38, 18)


class WealthDecision(Base):
    """Immutable, owner-scoped, nonbinding comparison from confirmed sources."""
    __tablename__ = "wealth_decisions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope: Mapped[str] = mapped_column(String(256))
    actor: Mapped[str] = mapped_column(String(256))
    mode: Mapped[str] = mapped_column(String(8))
    record: Mapped[dict] = mapped_column(JSON)


class RebalancePlan(Base):
    __tablename__ = "rebalance_plans"
    __table_args__ = (
        CheckConstraint(
            "status IN ('DRAFT','ACCEPTED','SUPERSEDED','EXPIRED')",
            name="ck_rebalance_status",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope: Mapped[str] = mapped_column(String(256), nullable=False, index=True)
    mandate_revision: Mapped[int] = mapped_column(nullable=False)
    snapshot_id: Mapped[str] = mapped_column(
        ForeignKey("book_snapshots.id", ondelete="RESTRICT"), nullable=False
    )
    config_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="DRAFT")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    feasible: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    infeasibility_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class RebalanceLeg(Base):
    __tablename__ = "rebalance_legs"
    __table_args__ = (
        CheckConstraint(
            "side IN ('BUY','SELL','EXCHANGE')", name="ck_leg_side"
        ),
        CheckConstraint(
            "instruction_type IN ('ORDER','MANUAL_INSTRUCTION','EXCHANGE')",
            name="ck_leg_instruction_type",
        ),
        CheckConstraint(
            "tax_impact IN ('NONE','GAIN','LOSS','UNKNOWN')", name="ck_leg_tax_impact"
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    plan_id: Mapped[str] = mapped_column(
        ForeignKey("rebalance_plans.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    account_id: Mapped[str] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False
    )
    account_type: Mapped[str] = mapped_column(String(32), nullable=False)
    fund_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    instrument_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    side: Mapped[str] = mapped_column(String(16), nullable=False)
    amount: Mapped[object] = mapped_column(_NUMERIC, nullable=False)  # unit: USD
    instruction_type: Mapped[str] = mapped_column(String(32), nullable=False)
    tax_impact: Mapped[str] = mapped_column(String(16), nullable=False, default="NONE")


class PlanReceipt(Base):
    __tablename__ = "plan_receipts"
    __table_args__ = (
        CheckConstraint(
            "status IN ('AWAITING_EVIDENCE','STATEMENT_SUPPORTED','DISCREPANCY','PARTIAL')",
            name="ck_receipt_status",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    plan_id: Mapped[str] = mapped_column(
        ForeignKey("rebalance_plans.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="AWAITING_EVIDENCE")
    evidence_ref: Mapped[str | None] = mapped_column(String(256), nullable=True)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
