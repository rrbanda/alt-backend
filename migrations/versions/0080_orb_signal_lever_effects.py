"""orb_signal_lever_effects: which levers acted on a REJECTED entry.

Adds orb_signals.lever_effects (JSON array, same shape as
orb_decision_attribution.lever_effects). A sizing rejection (BELOW_MIN_QUANTITY_*)
records the levers evaluated up to the step that took the size below the minimum,
so alt-agi can count the entries each lever blocked outright (no attribution row is
written for a rejected entry). Every other row gets '[]'.

No GRANT is needed: the table-level grants already cover a new column.

Revision ID: 0080_orb_signal_lever_effects
Revises: 0079_orb_lever_effects
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0080_orb_signal_lever_effects"
down_revision = "0079_orb_lever_effects"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "orb_signals",
        sa.Column(
            "lever_effects",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )


def downgrade() -> None:
    op.drop_column("orb_signals", "lever_effects")
