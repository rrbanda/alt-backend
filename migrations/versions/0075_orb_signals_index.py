"""orb_signals_index: add session_id index to orb_signals for export queries.

orb_signals has no index on session_id despite the intelligence export router
querying WHERE session_id=:sid in signals_snapshot(). At current row counts
(<30/session) performance is not affected, but the omission is architecturally
inconsistent with every other ORB table (all have session_id indexes).

Revision ID: 0075_orb_signals_index
Revises: 0074_orb_data_retention
"""
from alembic import op

revision = "0075_orb_signals_index"
down_revision = "0074_orb_data_retention"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_orb_signals_session_id",
        "orb_signals",
        ["session_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_orb_signals_session_id", table_name="orb_signals")
