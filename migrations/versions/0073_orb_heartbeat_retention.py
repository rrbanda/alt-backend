"""orb_heartbeat_retention: worker heartbeat column + data retention index.

Two changes:
1. Add last_active_at TIMESTAMPTZ to orb_sessions so the worker can write
   a heartbeat every 60s. The /live/worker-status endpoint reads this to
   report true worker liveness rather than inferring from time-of-day.

2. Add created_at index on orb_sessions for the data retention query
   (SELECT sessions older than 90 days). Without this, the cleanup query
   full-scans the sessions table.

Revision ID: 0073_orb_heartbeat_retention
"""
from alembic import op
import sqlalchemy as sa


revision = "0073_orb_heartbeat_retention"
down_revision = "0072_orb_perf_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Heartbeat column — NULL until the worker first updates it
    op.add_column(
        "orb_sessions",
        sa.Column(
            "last_active_at",
            sa.TIMESTAMP(timezone=True),
            nullable=True,
            comment="Updated by orb-worker every 60s; NULL means session not yet active or restored from DB",
        ),
    )

    # Index for data retention queries (archive sessions older than 90 days)
    op.create_index(
        "ix_orb_sessions_created_at",
        "orb_sessions",
        ["created_at"],
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index("ix_orb_sessions_created_at", table_name="orb_sessions", if_exists=True)
    op.drop_column("orb_sessions", "last_active_at")
