from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

_NUMERIC = Numeric(38, 18)


class RiskSnapshot(Base):
    __tablename__ = "risk_snapshots"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope: Mapped[str] = mapped_column(String(256), nullable=False, index=True)
    equity_usd: Mapped[object] = mapped_column(_NUMERIC, nullable=False)  # unit: USD
    household_equity_usd: Mapped[object] = mapped_column(_NUMERIC, nullable=False)  # unit: USD
    # JSON: {"TECH": "0.25"} — fractions as decimal strings
    sector_caps: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    existing_sector_usd: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    pending_reserves: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    # Stored exactly: 0.005 round-trips (C2, BT3)
    risk_fraction: Mapped[object] = mapped_column(_NUMERIC, nullable=False)  # unit: fraction
    funded_account_id: Mapped[str | None] = mapped_column(ForeignKey("accounts.id"))
    settled_cash_usd: Mapped[object | None] = mapped_column(_NUMERIC)
    # Gross capacities after external obligations; desk reservations are deducted under lock.
    remaining_heat_usd: Mapped[object | None] = mapped_column(_NUMERIC)
    funding_evidence_ref: Mapped[str | None] = mapped_column(String(256))
    as_of_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Reservation(Base):
    __tablename__ = "reservations"
    __table_args__ = (
        CheckConstraint(
            "status IN ('ACTIVE','RELEASED','CANCELLED')", name="ck_reservation_status"
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope: Mapped[str] = mapped_column(String(256), nullable=False, index=True)
    ticket_id: Mapped[str] = mapped_column(
        ForeignKey("tickets.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    leg_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    account_id: Mapped[str] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False
    )
    sector: Mapped[str] = mapped_column(String(64), nullable=False)
    reserved_shares: Mapped[object] = mapped_column(_NUMERIC, nullable=False)  # unit: shares
    reserved_usd: Mapped[object] = mapped_column(_NUMERIC, nullable=False)  # unit: USD
    fee_usd: Mapped[object | None] = mapped_column(_NUMERIC)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ACTIVE")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
