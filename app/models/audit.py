"""
Append-only audit chain.

C4: Per-scope chain head. SHA-256 over versioned RFC 8785 envelope containing
exact persisted UTC timestamp, event_id, actor, scope, event_type, causal_refs,
prev_hash, and redacted payload. Unique (scope, sequence) and (scope, event_id).
Application role cannot UPDATE or DELETE rows.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class AuditChainHead(Base):
    """Tracks the latest sequence number and hash per scope."""

    __tablename__ = "audit_chain_heads"
    __table_args__ = (UniqueConstraint("scope", name="uq_audit_head_scope"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    scope: Mapped[str] = mapped_column(String(256), nullable=False, unique=True)
    latest_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    latest_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, default="GENESIS"
    )
    latest_event_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AuditEvent(Base):
    """
    Immutable audit log. Rows are never updated or deleted by the application role.
    The chain hash is SHA-256 of the RFC 8785 canonical JSON of the AuditEnvelope.
    """

    __tablename__ = "audit_events"
    __table_args__ = (
        UniqueConstraint("scope", "sequence", name="uq_audit_scope_seq"),
        UniqueConstraint("scope", "event_id", name="uq_audit_scope_event"),
        CheckConstraint("sequence >= 1", name="ck_audit_sequence_positive"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    scope: Mapped[str] = mapped_column(String(256), nullable=False, index=True)
    sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)
    event_id: Mapped[str] = mapped_column(String(128), nullable=False)

    # Exact persisted UTC timestamp — do not regenerate at verify time (C4)
    timestamp_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    actor: Mapped[str] = mapped_column(String(256), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)

    # JSON array of causal refs (comma-separated event_ids or JSON string)
    causal_refs: Mapped[str | None] = mapped_column(Text, nullable=True)

    prev_hash: Mapped[str] = mapped_column(
        String(64), nullable=False
    )  # "GENESIS" for first event in scope
    payload_redacted: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON, no secrets

    # SHA-256 hex of the RFC 8785 canonical envelope
    event_hash: Mapped[str] = mapped_column(String(64), nullable=False)

    # Envelope schema version for forward compatibility
    envelope_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
