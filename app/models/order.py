from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Numeric,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

_NUMERIC = Numeric(38, 18)

_WAL_EVENT_TYPES = (
    "INTENT",
    "DISPATCH_STARTED",
    "ACK",
    "FILL",
    "PARTIAL_FILL",
    "REJECT",
    "UNKNOWN",
    "BUST",
    "CORRECTION",
)
_ORDER_STATUSES = (
    "INTENT",
    "DISPATCHED",
    "ACKNOWLEDGED",
    "FILLED",
    "PARTIAL_FILL",
    "REJECTED",
    "UNKNOWN",
    "CANCELLED",
)


class OrderWalEvent(Base):
    """Append-only WAL. Never UPDATE or DELETE (C3)."""

    __tablename__ = "order_wal_events"
    __table_args__ = (
        CheckConstraint(
            f"event_type IN ({','.join(repr(t) for t in _WAL_EVENT_TYPES)})",
            name="ck_wal_event_type",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    scope: Mapped[str] = mapped_column(String(256), nullable=False, index=True)
    leg_id: Mapped[str] = mapped_column(
        ForeignKey("ticket_legs.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    quantity: Mapped[object | None] = mapped_column(_NUMERIC, nullable=True)  # unit: shares
    price: Mapped[object | None] = mapped_column(_NUMERIC, nullable=True)  # unit: USD/share
    broker_ref: Mapped[str | None] = mapped_column(String(256), nullable=True)
    fee: Mapped[object | None] = mapped_column(_NUMERIC, nullable=True)  # unit: USD
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class OrderProjection(Base):
    """Mutable projection of order state. Never mutates immutable WAL."""

    __tablename__ = "order_projections"
    __table_args__ = (
        UniqueConstraint("leg_id", name="uq_order_projection_leg"),
        CheckConstraint(
            f"status IN ({','.join(repr(s) for s in _ORDER_STATUSES)})",
            name="ck_order_projection_status",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    leg_id: Mapped[str] = mapped_column(
        ForeignKey("ticket_legs.id", ondelete="RESTRICT"), nullable=False, unique=True
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="INTENT")
    confirmed_quantity: Mapped[Decimal] = mapped_column(_NUMERIC, nullable=False, default=0)
    broker_ref: Mapped[str | None] = mapped_column(String(256), nullable=True)
    protection_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reconciliation_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
