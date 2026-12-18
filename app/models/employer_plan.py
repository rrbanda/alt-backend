from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import JSON, CheckConstraint, Date, ForeignKey, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

_NUMERIC = Numeric(38, 18)


class EmployerPlan(Base):
    __tablename__ = "employer_plans"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope: Mapped[str] = mapped_column(String(256), nullable=False, index=True)
    account_id: Mapped[str] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False
    )
    provider: Mapped[str] = mapped_column(String(256), nullable=False)
    plan_name: Mapped[str] = mapped_column(String(256), nullable=False)
    plan_type: Mapped[str] = mapped_column(String(64), nullable=False)


class PlanFund(Base):
    """Fund menu item. fund_id is plan-scoped — not ticker (C2/C13)."""

    __tablename__ = "plan_funds"
    __table_args__ = (UniqueConstraint("plan_id", "fund_id", name="uq_plan_fund"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    plan_id: Mapped[str] = mapped_column(
        ForeignKey("employer_plans.id", ondelete="RESTRICT"), nullable=False
    )
    fund_id: Mapped[str] = mapped_column(String(128), nullable=False)  # plan-scoped, not ticker
    display_name: Mapped[str] = mapped_column(String(256), nullable=False)
    asset_class: Mapped[str] = mapped_column(String(64), nullable=False)
    min_increment: Mapped[Decimal] = mapped_column(_NUMERIC, nullable=False)  # unit: USD


class PlanElection(Base):
    __tablename__ = "plan_elections"
    __table_args__ = (
        UniqueConstraint(
            "plan_id",
            "participant_type",
            "source_code",
            "evidence_ref",
            "fund_id",
            name="uq_plan_election_record",
        ),
        CheckConstraint("participant_type IN ('EMPLOYEE', 'EMPLOYER')", name="ck_participant_type"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    plan_id: Mapped[str] = mapped_column(
        ForeignKey("employer_plans.id", ondelete="RESTRICT"), nullable=False
    )
    participant_type: Mapped[str] = mapped_column(String(16), nullable=False)
    fund_id: Mapped[str] = mapped_column(String(128), nullable=False)
    fraction: Mapped[Decimal] = mapped_column(_NUMERIC, nullable=False)  # unit: fraction
    # First applicable payroll date (not the provider's posting/acceptance date).
    effective_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    source_code: Mapped[str | None] = mapped_column(String(128))
    evidence_ref: Mapped[str | None] = mapped_column(String(256))
    evidence_kind: Mapped[str | None] = mapped_column(String(32))
    provider_accepted: Mapped[bool] = mapped_column(default=False, server_default="false")


class PlanBalanceValue(Base):
    """Controlled snapshot valuation, resolved by a trusted document reader (USD)."""

    __tablename__ = "plan_balance_values"
    snapshot_id: Mapped[str] = mapped_column(ForeignKey("book_snapshots.id"), primary_key=True)
    plan_id: Mapped[str] = mapped_column(ForeignKey("employer_plans.id"), primary_key=True)
    menu_ref: Mapped[str] = mapped_column(String(256), primary_key=True)
    fund_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    asset_class: Mapped[str] = mapped_column(String(64))
    market_value_usd: Mapped[Decimal] = mapped_column(_NUMERIC)


class PlanComparison(Base):
    __tablename__ = "plan_comparisons"
    __table_args__ = (
        UniqueConstraint("plan_id", "actor", "intent_key", name="uq_plan_comparison_command"),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    plan_id: Mapped[str] = mapped_column(ForeignKey("employer_plans.id"))
    actor: Mapped[str] = mapped_column(String(256))
    intent_key: Mapped[str] = mapped_column(String(128))
    input_digest: Mapped[str] = mapped_column(String(64))
    result: Mapped[dict[str, object]] = mapped_column(JSON)


class ParticipantDecision(Base):
    __tablename__ = "participant_decisions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    comparison_id: Mapped[str] = mapped_column(ForeignKey("plan_comparisons.id"), unique=True)
    receipt: Mapped[dict[str, Any]] = mapped_column(JSON)
