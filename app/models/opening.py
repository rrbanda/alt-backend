from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class OpeningJob(Base):
    __tablename__ = "opening_jobs"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("activation_runs.id"))
    signal: Mapped[str] = mapped_column(String(64))
    event: Mapped[str] = mapped_column(String(64))
    scope: Mapped[str] = mapped_column(String(256))
    due: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    deadline: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(24))
    reason: Mapped[str | None] = mapped_column(String(80))
    ticket_id: Mapped[str | None] = mapped_column(ForeignKey("tickets.id"))


class OpeningPreflight(Base):
    """Internal single-use underwriting references. No public writer."""

    __tablename__ = "opening_preflights"
    job_id: Mapped[str] = mapped_column(ForeignKey("opening_jobs.id"), primary_key=True)
    risk_id: Mapped[str] = mapped_column(ForeignKey("risk_snapshots.id"))
    signal_id: Mapped[str] = mapped_column(ForeignKey("signals.id"))
    terms: Mapped[dict[str, Any]] = mapped_column(JSON)


class BasicObservation(Base):
    __tablename__ = "basic_observations"
    job_id: Mapped[str] = mapped_column(ForeignKey("opening_jobs.id"), primary_key=True)
    outcome: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
