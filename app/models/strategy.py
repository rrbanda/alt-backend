from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

_NUMERIC = Numeric(38, 18)


class Strategy(Base):
    __tablename__ = "strategies"
    __table_args__ = (
        CheckConstraint(
            # Only RESEARCH_ONLY allowed until E02/E03 obtained (WP04)
            "status IN ('RESEARCH_ONLY','PAPER_ELIGIBLE','LIVE_ELIGIBLE')",
            name="ck_strategy_status",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    version: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="RESEARCH_ONLY")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class ScanRun(Base):
    __tablename__ = "scan_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('RUNNING','COMPLETED','FAILED','STALE')", name="ck_scan_status"
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    strategy_id: Mapped[str] = mapped_column(
        ForeignKey("strategies.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    scope: Mapped[str] = mapped_column(String(256), nullable=False, index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="RUNNING")
    candidate_count: Mapped[int] = mapped_column(nullable=False, default=0)
    stale: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class Signal(Base):
    __tablename__ = "signals"
    __table_args__ = (
        CheckConstraint(
            "sue IS NOT NULL OR session_window='ORB_RANGE_STOP_15M_V1'",
            name="ck_sue_except_day_breakout",
        ),
        CheckConstraint(
            "eligibility_status IN ('ELIGIBLE','INELIGIBLE','ENTRY_GAP_EXCEEDED',"
            "'DATA_UNAVAILABLE','INSUFFICIENT_HISTORY','PRE_ANNOUNCEMENT')",
            name="ck_signal_eligibility",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scan_run_id: Mapped[str] = mapped_column(
        ForeignKey("scan_runs.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    instrument_id: Mapped[str] = mapped_column(String(128), nullable=False)
    display_ticker: Mapped[str] = mapped_column(String(32), nullable=False)
    sue: Mapped[object | None] = mapped_column(
        _NUMERIC, nullable=True
    )  # std devs; not applicable to DAY ORB
    entry_reference_price: Mapped[object] = mapped_column(
        _NUMERIC, nullable=False
    )  # unit: USD/share
    stop_price: Mapped[object] = mapped_column(_NUMERIC, nullable=False)  # unit: USD/share
    proposed_bound: Mapped[object] = mapped_column(_NUMERIC, nullable=False)  # unit: USD/share
    session_window: Mapped[str] = mapped_column(String(32), nullable=False)
    eligibility_status: Mapped[str] = mapped_column(String(32), nullable=False)
    ineligibility_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class DeskScan(Base):
    __tablename__ = "desk_scans"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope: Mapped[str] = mapped_column(String(256), index=True)
    mode: Mapped[str] = mapped_column(String(8))
    session: Mapped[date] = mapped_column(Date)
    created: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    result: Mapped[dict[str, Any]] = mapped_column(JSON)
    selections: Mapped[list[Any]] = mapped_column(JSON)
    evidence: Mapped[dict[str, Any]] = mapped_column(JSON)


class StrategyActivation(Base):
    __tablename__ = "strategy_activations"
    __table_args__ = (
        UniqueConstraint("scope", "actor", "mode", "account_id", name="uq_activation_account"),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope: Mapped[str] = mapped_column(String(256))
    actor: Mapped[str] = mapped_column(String(256))
    mode: Mapped[str] = mapped_column(String(8))
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"))
    version: Mapped[str] = mapped_column(String(128))
    revision: Mapped[int] = mapped_column()
    active: Mapped[bool] = mapped_column()
    requested_limits: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    signed_grant: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    next_check: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class ActivationRun(Base):
    __tablename__ = "activation_runs"
    __table_args__ = (
        UniqueConstraint("activation_id", "revision", "session", name="uq_activation_slot"),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    activation_id: Mapped[str] = mapped_column(ForeignKey("strategy_activations.id"), index=True)
    version: Mapped[str] = mapped_column(String(128))
    revision: Mapped[int] = mapped_column()
    session: Mapped[date] = mapped_column(Date)
    observed: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    scan_id: Mapped[str | None] = mapped_column(ForeignKey("desk_scans.id"))
    result: Mapped[dict[str, Any]] = mapped_column(JSON)
