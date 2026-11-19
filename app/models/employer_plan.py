from __future__ import annotations

from datetime import date

from sqlalchemy import CheckConstraint, Date, ForeignKey, Numeric, String, UniqueConstraint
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
    provider: Mapped[str] = mapped_column(String(128), nullable=False)
    plan_name: Mapped[str] = mapped_column(String(256), nullable=False)
    plan_type: Mapped[str] = mapped_column(String(64), nullable=False)


class PlanFund(Base):
    """Fund menu item. fund_id is plan-scoped — not ticker (C2/C13)."""

    __tablename__ = "plan_funds"
    __table_args__ = (
        UniqueConstraint("plan_id", "fund_id", name="uq_plan_fund"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    plan_id: Mapped[str] = mapped_column(
        ForeignKey("employer_plans.id", ondelete="RESTRICT"), nullable=False
    )
    fund_id: Mapped[str] = mapped_column(String(128), nullable=False)  # plan-scoped, not ticker
    display_name: Mapped[str] = mapped_column(String(256), nullable=False)
    asset_class: Mapped[str] = mapped_column(String(64), nullable=False)
    min_increment: Mapped[object] = mapped_column(_NUMERIC, nullable=False)  # unit: USD


class PlanElection(Base):
    __tablename__ = "plan_elections"
    __table_args__ = (
        UniqueConstraint("plan_id", "participant_type", "fund_id", name="uq_plan_election"),
        CheckConstraint(
            "participant_type IN ('EMPLOYEE', 'EMPLOYER')", name="ck_participant_type"
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    plan_id: Mapped[str] = mapped_column(
        ForeignKey("employer_plans.id", ondelete="RESTRICT"), nullable=False
    )
    participant_type: Mapped[str] = mapped_column(String(16), nullable=False)
    fund_id: Mapped[str] = mapped_column(String(128), nullable=False)
    fraction: Mapped[object] = mapped_column(_NUMERIC, nullable=False)  # unit: fraction
    effective_date: Mapped[date | None] = mapped_column(Date, nullable=True)
