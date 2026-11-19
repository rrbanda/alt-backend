"""platform bootstrap — gate, job_lease, audit chain

Revision ID: 0001
Revises:
Create Date: 2026-11-18

WP01: trading_gates (scoped, C7), job_leases (fenced, C5),
audit_chain_heads and audit_events (append-only, C4).
Financial columns use numeric(38,18) with named unit (C2).
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # --- Trading gate (C7: scoped, not singleton) ---
    op.create_table(
        "trading_gates",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("environment", sa.String(32), nullable=False),
        sa.Column("installation_id", sa.String(128), nullable=False),
        sa.Column("gate_status", sa.String(16), nullable=False, server_default="CLOSED"),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("updated_by", sa.String(256), nullable=True),
        sa.UniqueConstraint("environment", "installation_id", name="uq_gate_scope"),
        sa.CheckConstraint(
            "gate_status IN ('OPEN', 'CLOSED', 'FROZEN')", name="ck_gate_status"
        ),
    )

    # --- Job lease (C5: lease table only; no production process elected) ---
    op.create_table(
        "job_leases",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("job_kind", sa.String(64), nullable=False),
        sa.Column("session_window", sa.String(32), nullable=False),
        sa.Column("lease_generation", sa.Integer, nullable=False, server_default="1"),
        sa.Column("holder_id", sa.String(256), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cursor", sa.Text, nullable=True),
        sa.Column("acquired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("scope", "job_kind", "session_window", name="uq_job_lease_window"),
    )

    # --- Audit chain heads ---
    op.create_table(
        "audit_chain_heads",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("scope", sa.String(256), nullable=False, unique=True),
        sa.Column("latest_sequence", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("latest_hash", sa.String(64), nullable=False, server_default="GENESIS"),
        sa.Column("latest_event_id", sa.String(128), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("scope", name="uq_audit_head_scope"),
    )

    # --- Audit events (append-only; role constraint applied after table creation) ---
    op.create_table(
        "audit_events",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("sequence", sa.BigInteger, nullable=False),
        sa.Column("event_id", sa.String(128), nullable=False),
        sa.Column("timestamp_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor", sa.String(256), nullable=False),
        sa.Column("event_type", sa.String(64), nullable=False),
        sa.Column("causal_refs", sa.Text, nullable=True),
        sa.Column("prev_hash", sa.String(64), nullable=False),
        sa.Column("payload_redacted", sa.Text, nullable=True),
        sa.Column("event_hash", sa.String(64), nullable=False),
        sa.Column("envelope_version", sa.Integer, nullable=False, server_default="1"),
        sa.UniqueConstraint("scope", "sequence", name="uq_audit_scope_seq"),
        sa.UniqueConstraint("scope", "event_id", name="uq_audit_scope_event"),
        sa.CheckConstraint("sequence >= 1", name="ck_audit_sequence_positive"),
    )
    op.create_index("ix_audit_events_scope", "audit_events", ["scope"])

    # Deny UPDATE/DELETE on audit_events for the application role (C4).
    # 'alt_app' is the application DB role; adjust to match your deployment.
    # In test environments the same user may own the table and this REVOKE is a no-op.
    op.execute(
        "DO $$ BEGIN "
        "IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'alt_app') THEN "
        "REVOKE UPDATE, DELETE ON audit_events FROM alt_app; "
        "END IF; "
        "END $$"
    )


def downgrade() -> None:
    op.drop_index("ix_audit_events_scope", table_name="audit_events")
    op.drop_table("audit_events")
    op.drop_table("audit_chain_heads")
    op.drop_table("job_leases")
    op.drop_table("trading_gates")
