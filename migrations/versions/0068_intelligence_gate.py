"""intelligence_gate: add tier and watchlist columns to attribution; reflect gate-at-freeze architecture.

Adds two columns to orb_decision_attribution:
- intelligence_tier: "approved" | "doubtful" | "unranked"
  Records which tier the intelligence ranked this symbol into at candidate freeze time.
- watchlist_included: boolean
  True if the symbol was armed for breakout detection during the entry window.
  False means intelligence gate excluded it (active_paper mode, doubtful tier).

The shadow_quantity column is preserved for backward compatibility with existing
records but is deprecated — the gate architecture does not compute shadow quantities.
New records will have shadow_quantity = NULL.

The consumption_result column gains two new valid values:
- "GATE_EXCLUDED": symbol was excluded from watchlist by intelligence gate
- "GATE_APPROVED": symbol passed the intelligence gate, full baseline submitted
Existing values (ACTIVE_PAPER, SHADOW_ONLY, FALLBACK, DISABLED) remain valid
for records produced before this migration.

Revision ID: 0068_intelligence_gate
Revises: 0067_intelligence_attribution
Create Date: 2026-11-28
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0068_intelligence_gate"
down_revision = "0067_intelligence_attribution"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # intelligence_tier: which tier the candidate was assigned at freeze time
    op.add_column(
        "orb_decision_attribution",
        sa.Column(
            "intelligence_tier",
            sa.Text,
            nullable=True,
            comment="approved | doubtful | unranked — set at candidate freeze time",
        ),
    )
    # watchlist_included: was this symbol armed for breakout detection?
    op.add_column(
        "orb_decision_attribution",
        sa.Column(
            "watchlist_included",
            sa.Boolean,
            nullable=True,
            comment="True = symbol was in breakout watchlist; False = gate excluded it",
        ),
    )
    # Update setup_db.py grant to include new columns (they inherit table grants)
    # No explicit GRANT needed — existing GRANT SELECT,INSERT,UPDATE ON TABLE covers all columns.

    op.create_index(
        "idx_decision_attr_tier",
        "orb_decision_attribution",
        ["session_id", "intelligence_tier"],
    )


def downgrade() -> None:
    op.drop_index("idx_decision_attr_tier", table_name="orb_decision_attribution")
    op.drop_column("orb_decision_attribution", "watchlist_included")
    op.drop_column("orb_decision_attribution", "intelligence_tier")
