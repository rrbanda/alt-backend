from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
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
    strategy_version: Mapped[str | None] = mapped_column(String(128), nullable=True)
    instrument_id: Mapped[str] = mapped_column(String(128), nullable=False)
    display_ticker: Mapped[str] = mapped_column(String(32), nullable=False)
    channel: Mapped[str | None] = mapped_column(String(16), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="OPEN")
    bound_price: Mapped[Decimal] = mapped_column(_NUMERIC, nullable=False)
    stop_price: Mapped[Decimal] = mapped_column(_NUMERIC, nullable=False)
    proposed_shares: Mapped[Decimal] = mapped_column(_NUMERIC, nullable=False)
    revision: Mapped[int] = mapped_column(server_default="1")
    mode: Mapped[str | None] = mapped_column(String(16))
    policy_version: Mapped[str | None] = mapped_column(String(64))
    protection_policy: Mapped[str | None] = mapped_column(String(32))
    quote_policy: Mapped[str | None] = mapped_column(String(32))
    qualification_digest: Mapped[str | None] = mapped_column(String(64))
    day_candidate: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    inventory_digest: Mapped[str | None] = mapped_column(String(64))
    broker_balance_terms: Mapped[str | None] = mapped_column(Text)
    conformance_fee_usd: Mapped[Decimal | None] = mapped_column(_NUMERIC)
    entry_tif: Mapped[str | None] = mapped_column(String(8))
    stop_tif: Mapped[str | None] = mapped_column(String(8))
    # Only a trusted issuer may freeze the digest and certify its evidence interval.
    manifest_digest: Mapped[str | None] = mapped_column(String(64))
    evidence_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    evidence_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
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
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )


class TicketLeg(Base):
    __tablename__ = "ticket_legs"
    __table_args__ = (CheckConstraint("side IN ('BUY','SELL')", name="ck_ticket_leg_side"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    ticket_id: Mapped[str] = mapped_column(
        ForeignKey("tickets.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    account_id: Mapped[str] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False
    )
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(_NUMERIC, nullable=False)
    broker_account_ref: Mapped[str | None] = mapped_column(String(256))
    intent_id: Mapped[str | None] = mapped_column(String(64), nullable=True)


class TicketClaim(Base):
    """One durable winning command per ticket; retained on expiry/clearance."""

    __tablename__ = "ticket_claims"
    __table_args__ = (UniqueConstraint("scope", "command_key", name="uq_ticket_claim_command"),)

    ticket_id: Mapped[str] = mapped_column(ForeignKey("tickets.id"), primary_key=True)
    scope: Mapped[str] = mapped_column(String(256))
    command_key: Mapped[str] = mapped_column(String(128))
    request_digest: Mapped[str] = mapped_column(String(64))
    actor: Mapped[str] = mapped_column(String(256))
    channel: Mapped[str] = mapped_column(String(16))
    manifest: Mapped[str] = mapped_column(Text)
    enrolled_key_id: Mapped[str | None] = mapped_column(String(128))
    signature_hex: Mapped[str | None] = mapped_column(String(128))
    result_json: Mapped[str] = mapped_column(Text)


class EnrolledSigner(Base):
    """Provisioned out-of-band; no public enrollment or update endpoint."""

    __tablename__ = "ticket_signers"
    key_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    actor: Mapped[str] = mapped_column(String(256))
    scope: Mapped[str] = mapped_column(String(256))
    public_key_hex: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked: Mapped[bool] = mapped_column(default=False)
