from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import CheckConstraint, DateTime, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class Account(Base):
    __tablename__ = "accounts"
    __table_args__ = (
        UniqueConstraint("scope", "broker_account_ref", name="uq_account_scope_ref"),
        CheckConstraint(
            "type IN ('IRA_TRADITIONAL','IRA_ROTH','TAXABLE','PLAN_401K','OTHER')",
            name="ck_account_type",
        ),
        CheckConstraint(
            "sync_status IN ('PENDING','SYNCED','STALE','ERROR','DISCONNECTED')",
            name="ck_account_sync_status",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope: Mapped[str] = mapped_column(String(256), nullable=False, index=True)
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    broker_account_ref: Mapped[str | None] = mapped_column(String(256), nullable=True)
    sync_status: Mapped[str] = mapped_column(String(32), nullable=False, default="PENDING")
    connected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    disconnected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
