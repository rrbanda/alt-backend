"""orb_lever_effects: per-lever counterfactual attribution on each entry decision.

Adds orb_decision_attribution.lever_effects, an ordered JSON array with one object
per post-allocation size lever (see app/orb_entry.py LeverEffect and
docs/data-model.md). Rows written before this migration get '[]'.

No GRANT is needed: the table-level grants from 0067 and ops/portable/setup_db.py
(executor INSERT/UPDATE/SELECT, reader SELECT) already cover a new column.

Revision ID: 0079_orb_lever_effects
Revises: 0078_drop_alt_mom_tables
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0079_orb_lever_effects"
down_revision = "0078_drop_alt_mom_tables"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "orb_decision_attribution",
        sa.Column(
            "lever_effects",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )


def downgrade() -> None:
    op.drop_column("orb_decision_attribution", "lever_effects")
