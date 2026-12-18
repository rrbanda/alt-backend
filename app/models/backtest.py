from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Numeric,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

_NUMERIC = Numeric(38, 18)


class Backtest(Base):
    __tablename__ = "backtests"
    __table_args__ = (
        CheckConstraint(
            "status IN ('PENDING','RUNNING','COMPLETED','FAILED')", name="ck_backtest_status"
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    strategy_id: Mapped[str] = mapped_column(
        ForeignKey("strategies.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    dataset_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    date_range_start: Mapped[date] = mapped_column(Date, nullable=False)
    date_range_end: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    gross_return: Mapped[object | None] = mapped_column(_NUMERIC, nullable=True)  # unit: USD
    net_return: Mapped[object | None] = mapped_column(_NUMERIC, nullable=True)  # unit: USD
    net_r: Mapped[object | None] = mapped_column(_NUMERIC, nullable=True)  # unit: fraction
    report_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class ResearchTrial(Base):
    __tablename__ = "research_trials"
    __table_args__ = (
        UniqueConstraint("scope", "mode", "registry_id", name="uq_scoped_trial_registry"),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope: Mapped[str] = mapped_column(String(256))
    mode: Mapped[str] = mapped_column(String(8))
    registry_id: Mapped[str] = mapped_column(String(256))
    terms: Mapped[dict[str, Any]] = mapped_column(JSON)
    state: Mapped[str] = mapped_column(String(32))
    report: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    trace: Mapped[dict[str, Any] | None] = mapped_column(JSON)


class RegisteredWindow(Base):
    """Dataset assignment is permanent, including after a failed run."""

    __tablename__ = "registered_research_windows"
    __table_args__ = (
        UniqueConstraint("scope", "mode", "dataset", name="uq_registered_dataset"),
        UniqueConstraint("scope", "mode", "registry_id", name="uq_registered_name"),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope: Mapped[str] = mapped_column(String(256))
    mode: Mapped[str] = mapped_column(String(8))
    registry_id: Mapped[str] = mapped_column(String(256))
    dataset: Mapped[str] = mapped_column(String(64))
    phase: Mapped[str] = mapped_column(String(32))
    terms: Mapped[dict[str, Any]] = mapped_column(JSON)
