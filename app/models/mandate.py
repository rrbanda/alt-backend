from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

_NUMERIC = Numeric(38, 18)


class Mandate(Base):
    __tablename__ = "mandates"
    __table_args__ = (UniqueConstraint("scope", "revision", name="uq_mandate_scope_revision"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope: Mapped[str] = mapped_column(String(256), nullable=False, index=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    # JSON: {"EQUITY": "0.70", "BOND": "0.25", "CASH": "0.05"} — fractions as decimal strings
    targets: Mapped[str] = mapped_column(Text, nullable=False)
    desk_terms: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    # Stored as percentage points (5.0 = 5 pp), not fraction — C2 unit named
    drift_threshold_pct: Mapped[object] = mapped_column(_NUMERIC, nullable=False)
    confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    confirmed_by: Mapped[str] = mapped_column(String(256), nullable=False)
