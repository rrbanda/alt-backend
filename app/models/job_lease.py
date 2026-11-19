"""
Job lease table for fenced leader election.

One row per (scope, job_kind, session_window). The fencing generation
prevents a stale lease owner from committing results after losing the lease.
No production process is elected in WP01 (C5).
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class JobLease(Base):
    __tablename__ = "job_leases"
    __table_args__ = (
        UniqueConstraint("scope", "job_kind", "session_window", name="uq_job_lease_window"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)

    # Scope: f"{environment}:{installation_id}"
    scope: Mapped[str] = mapped_column(String(256), nullable=False)

    # e.g. "pead_scan", "drift_monitor", "reconciliation"
    job_kind: Mapped[str] = mapped_column(String(64), nullable=False)

    # Exchange session window, e.g. "2026-11-18" or "2026-11-18T14:30"
    session_window: Mapped[str] = mapped_column(String(32), nullable=False)

    # Monotonically increasing; a claimant must present this to commit results
    lease_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    # Identity of the current lease holder
    holder_id: Mapped[str | None] = mapped_column(String(256), nullable=True)

    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Resumption cursor; opaque string (e.g. page token or last-processed ID)
    cursor: Mapped[str | None] = mapped_column(Text, nullable=True)

    acquired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
