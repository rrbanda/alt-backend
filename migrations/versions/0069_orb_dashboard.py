"""orb_dashboard: pre-market scan table and session stats column.

Gap 1: orb_premarket_scans — persists the raw TradingView scan results
  (up to 200 gap candidates) so a dashboard can show the full 8 AM
  starting universe before any filtering.

Gap 3: orb_sessions.session_stats — JSONB column written at session end
  with entries_attempted, filled, stopped, target_hit, gross_pnl so the
  day-view dashboard can show session-level performance without log parsing.

Revision ID: 0069_orb_dashboard
"""
import sqlalchemy as sa
from alembic import op

revision = "0069_orb_dashboard"
down_revision = "0068_intelligence_gate"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. Pre-market scan candidates — raw TradingView results before filtering
    op.create_table(
        "orb_premarket_scans",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column(
            "session_id", sa.Text(),
            sa.ForeignKey("orb_sessions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("source", sa.Text(), nullable=False, server_default="tradingview"),
        sa.Column("scanned_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("total_returned", sa.Integer(), nullable=False),
        # Full list of raw candidates as returned by the scan source.
        # For TradingView: [{symbol, gap_pct, relative_volume, close, atr, ...}]
        sa.Column("candidates", sa.dialects.postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
    )
    op.create_index(
        "ix_orb_premarket_scans_session_id",
        "orb_premarket_scans",
        ["session_id"],
    )

    # 2. Session-level performance summary on orb_sessions
    # Written once at orb_session_complete with the in-memory _session_stats dict.
    # Schema: {attempted, filled, stopped, target_hit, eod, gross_pnl}
    op.add_column(
        "orb_sessions",
        sa.Column("session_stats", sa.dialects.postgresql.JSONB(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("orb_sessions", "session_stats")
    op.drop_index("ix_orb_premarket_scans_session_id", table_name="orb_premarket_scans")
    op.drop_table("orb_premarket_scans")
