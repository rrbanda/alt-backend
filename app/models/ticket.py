from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

_NUMERIC = Numeric(38, 18)


class Ticket(Base):
    __tablename__ = "tickets"
    __table_args__ = (
        UniqueConstraint("scope", "idempotency_key", name="uq_ticket_idempotency"),
        CheckConstraint(
            "channel IS NULL OR channel IN ('MANUAL','GATEWAY')", name="ck_ticket_channel"
        ),
        CheckConstraint(
            "status IN ('OPEN','MANUAL_CLAIMED','GATEWAY_CLAIMED','AUTHORIZED',"
            "'DECLINED','EXPIRED','PENDING_CLEARANCE','RETIRED')",
            name="ck_ticket_status",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope: Mapped[str] = mapped_column(String(256), nullable=False, index=True)
    signal_id: Mapped[str | None] = mapped_column(
        ForeignKey("signals.id", ondelete="RESTRICT"), nullable=True
    )
    strategy_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    instrument_id: Mapped[str] = mapped_column(String(128), nullable=False)
    display_ticker: Mapped[str] = mapped_column(String(32), nullable=False)
    channel: Mapped[str | None] = mapped_column(String(16), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="OPEN")
    bound_price: Mapped[object] = mapped_column(_NUMERIC, nullable=False)    # unit: USD/share
    stop_price: Mapped[object] = mapped_column(_NUMERIC, nullable=False)     # unit: USD/share
    proposed_shares: Mapped[object] = mapped_column(_NUMERIC, nullable=False) # unit: shares
    authorized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(256), nullable=False)
    source_revision: Mapped[str | None] = mapped_column(String(64), nullable=True)
    mandate_revision: Mapped[int | None] = mapped_column(nullable=True)
    snapshot_revision: Mapped[str | None] = mapped_column(String(64), nullable=True)
    risk_snapshot_id: Mapped[str | None] = mapped_column(
        ForeignKey("risk_snapshots.id", ondelete="RESTRICT"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )


class TicketLeg(Base):
    __tablename__ = "ticket_legs"
    __table_args__ = (
        CheckConstraint("side IN ('BUY','SELL')", name="ck_ticket_leg_side"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    ticket_id: Mapped[str] = mapped_column(
        ForeignKey("tickets.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    account_id: Mapped[str] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False
    )
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    quantity: Mapped[object] = mapped_column(_NUMERIC, nullable=False)  # unit: shares
    intent_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
