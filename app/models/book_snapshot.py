from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import JSON, Boolean, CheckConstraint, Date, DateTime, ForeignKey, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

_NUMERIC = Numeric(38, 18)


class BookSnapshot(Base):
    __tablename__ = "book_snapshots"
    __table_args__ = (
        CheckConstraint("snapshot_type IN ('FULL', 'DELTA')", name="ck_snapshot_type"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope: Mapped[str] = mapped_column(String(256), nullable=False, index=True)
    account_id: Mapped[str] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False
    )
    source_id: Mapped[str] = mapped_column(String(256), nullable=False)
    file_digest: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    snapshot_type: Mapped[str] = mapped_column(String(8), nullable=False)
    as_of_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    received_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    effective_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    control_total: Mapped[object | None] = mapped_column(_NUMERIC, nullable=True)  # unit: USD
    matched: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    superseded_by: Mapped[str | None] = mapped_column(String(64), nullable=True)


class ImportTerms(Base):
    __tablename__ = "participant_import_terms"
    id: Mapped[str] = mapped_column(ForeignKey("book_snapshots.id"), primary_key=True)
    rows: Mapped[list[Any]] = mapped_column(JSON)
    base: Mapped[str | None] = mapped_column(String(64))
    source_ref: Mapped[str] = mapped_column(ForeignKey("participant_sources.id"))
    observed: Mapped[date] = mapped_column(Date)
