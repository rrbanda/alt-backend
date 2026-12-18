"""Immutable per-execution sell authorization and mutable broker observations."""

from decimal import Decimal
from typing import Any

from sqlalchemy import JSON, Boolean, ForeignKey, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class EntryRelease(Base):
    """Issuer's time-limited dispatch release; source changes revoke, never rearm."""

    __tablename__ = "entry_releases"
    ticket_id: Mapped[str] = mapped_column(ForeignKey("tickets.id"), primary_key=True)
    manifest_digest: Mapped[str] = mapped_column(String(64))
    signal_id: Mapped[str] = mapped_column(ForeignKey("signals.id"), index=True)
    scan_id: Mapped[str] = mapped_column(ForeignKey("scan_runs.id"), index=True)
    strategy_id: Mapped[str] = mapped_column(ForeignKey("strategies.id"), index=True)
    qualification_trial_id: Mapped[str | None] = mapped_column(
        ForeignKey("research_trials.id"), index=True
    )
    revoked: Mapped[bool] = mapped_column(Boolean, nullable=False)


class ManagedEntry(Base):
    __tablename__ = "managed_entries"
    leg_id: Mapped[str] = mapped_column(ForeignKey("ticket_legs.id"), primary_key=True)
    scope: Mapped[str] = mapped_column(String(256), index=True)
    terms: Mapped[dict[str, Any]] = mapped_column(JSON)
    state: Mapped[str] = mapped_column(String(16))
    observation: Mapped[dict[str, Any] | None] = mapped_column(JSON)


class AuctionAttempt(Base):
    """Append-only send claim. Never reclaim after a crash or a lost response."""

    __tablename__ = "auction_attempts"
    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    leg_id: Mapped[str] = mapped_column(ForeignKey("managed_entries.leg_id"), index=True)
    terms: Mapped[dict[str, Any]] = mapped_column(JSON)


class ProtectionLot(Base):
    __tablename__ = "protection_lots"
    __table_args__ = (
        UniqueConstraint("scope", "account_id", "execution_id", name="uq_stop_execution"),
    )
    id: Mapped[str] = mapped_column(String(48), primary_key=True)  # native client order ID
    scope: Mapped[str] = mapped_column(String(256))
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"))
    leg_id: Mapped[str] = mapped_column(ForeignKey("ticket_legs.id"), index=True)
    execution_id: Mapped[str] = mapped_column(String(256))
    terms: Mapped[dict[str, Any]] = mapped_column(JSON)
    qty: Mapped[Decimal] = mapped_column(Numeric(38, 18))
    state: Mapped[str] = mapped_column(String(16))
    native_id: Mapped[str | None] = mapped_column(String(64))
    observed: Mapped[dict[str, Any] | None] = mapped_column(JSON)
