"""
Scoped trading gate.

C7: not a singleton (id=1). One row per (environment, installation).
A missing or invalid scope fails closed for that scope.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import CheckConstraint, DateTime, String, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class TradingGate(Base):
    __tablename__ = "trading_gates"
    __table_args__ = (
        UniqueConstraint("environment", "installation_id", name="uq_gate_scope"),
        CheckConstraint(
            "gate_status IN ('OPEN', 'CLOSED', 'FROZEN')",
            name="ck_gate_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    installation_id: Mapped[str] = mapped_column(String(128), nullable=False)
    gate_status: Mapped[str] = mapped_column(String(16), nullable=False, default="CLOSED")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
    updated_by: Mapped[str | None] = mapped_column(String(256), nullable=True)
