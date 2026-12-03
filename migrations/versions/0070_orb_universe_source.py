"""orb_universe_source: add source column to orb_universe.

Records where each universe symbol came from so the dashboard can
distinguish catalyst gap movers (scan), fallback large-caps (adv_fallback),
and guaranteed ETF floor entries (etf_floor).

Values:
  scan          — from TradingView pre-market gap scan (best quality)
  adv_fallback  — from ADV top-30 when scan unavailable
  etf_floor     — SPY or QQQ added as permanent daily floor candidate

Revision ID: 0070_orb_universe_source
"""
import sqlalchemy as sa
from alembic import op

revision = "0070_orb_universe_source"
down_revision = "0069_orb_dashboard"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "orb_universe",
        sa.Column(
            "source",
            sa.Text(),
            nullable=False,
            server_default="scan",   # safe default for existing rows
        ),
    )
    op.create_index(
        "ix_orb_universe_source",
        "orb_universe",
        ["source"],
    )


def downgrade() -> None:
    op.drop_index("ix_orb_universe_source", table_name="orb_universe")
    op.drop_column("orb_universe", "source")
