"""orb_liquidity_volume: persist estimated full-market OR volume per candidate.

orb_opening_ranges.or_volume is IEX volume (a few percent of the tape). The 1%
liquidity cap uses liquidity_volume = or_volume / IEX share of 20-day volume, so a
restarted session sizes positions the same way as the original one.

Revision ID: 0077_orb_liquidity_volume
Revises: 0076_orb_controls
"""
import sqlalchemy as sa
from alembic import op

revision = "0077_orb_liquidity_volume"
down_revision = "0076_orb_controls"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("orb_opening_ranges", sa.Column("liquidity_volume", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column("orb_opening_ranges", "liquidity_volume")
