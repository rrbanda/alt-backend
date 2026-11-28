"""intelligence_attribution: decision and shadow attribution for the ORB intelligence loop.

Revision ID: 0067_intelligence_attribution
Revises: 0066_orb_schema
Create Date: 2026-11-28
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0067_intelligence_attribution"
down_revision = "0066_orb_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "orb_decision_attribution",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("session_id", sa.Text, sa.ForeignKey("orb_sessions.id"), nullable=False),
        sa.Column("signal_id", sa.Text, sa.ForeignKey("orb_signals.id"), nullable=True),
        sa.Column("account_id", sa.Text, nullable=False),
        sa.Column("symbol", sa.Text, nullable=False),
        sa.Column("candidate_snapshot_id", sa.Text, nullable=True),
        sa.Column("candidate_content_digest", sa.Text, nullable=True),
        sa.Column("intelligence_ids_considered", sa.ARRAY(sa.Text), server_default="{}"),
        sa.Column("intelligence_ids_applied", sa.ARRAY(sa.Text), server_default="{}"),
        sa.Column("intelligence_receipt_time", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_timestamp", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("policy_id", sa.Text, nullable=False, server_default="BASELINE"),
        sa.Column("policy_version", sa.Text, nullable=False, server_default=""),
        sa.Column("baseline_quantity", sa.Integer, nullable=True),
        sa.Column("shadow_quantity", sa.Integer, nullable=True),
        sa.Column("actual_quantity", sa.Integer, nullable=True),
        sa.Column("consumption_result", sa.Text, nullable=False, server_default="FALLBACK"),
        sa.Column("reason_code", sa.Text, nullable=True),
        sa.Column("telemetry_error", sa.Text, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("idx_decision_attr_session", "orb_decision_attribution", ["session_id"])
    op.create_index("idx_decision_attr_signal", "orb_decision_attribution", ["signal_id"])

    # Grant INSERT to executor role (orb_worker persists attribution)
    op.execute(
        "DO $$ BEGIN "
        "IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='alt_paper_executor') THEN "
        "GRANT INSERT ON orb_decision_attribution TO alt_paper_executor; "
        "END IF; END $$"
    )
    # Grant SELECT to reader role (intelligence-export and analytics)
    op.execute(
        "DO $$ BEGIN "
        "IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='alt_paper_reader') THEN "
        "GRANT SELECT ON orb_decision_attribution TO alt_paper_reader; "
        "END IF; END $$"
    )


def downgrade() -> None:
    op.drop_table("orb_decision_attribution")
