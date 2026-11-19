"""AR-001: scoped scan results and evidence as observed at scan time."""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"


def upgrade():
    op.create_table(
        "research_trials",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("mode", sa.String(8), nullable=False),
        sa.Column("registry_id", sa.String(256), nullable=False),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("terms", sa.JSON(), nullable=False),
        sa.Column("report", sa.JSON()),
        sa.Column("trace", sa.JSON()),
        sa.UniqueConstraint("scope", "mode", "registry_id", name="uq_scoped_trial_registry"),
    )
    op.create_table(
        "desk_scans",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("mode", sa.String(8), nullable=False),
        sa.Column("session", sa.Date(), nullable=False),
        sa.Column("created", sa.DateTime(timezone=True), nullable=False),
        *[
            sa.Column(name, sa.JSON(), nullable=False)
            for name in ("result", "selections", "evidence")
        ],
    )
    op.create_index("ix_desk_scans_scope", "desk_scans", ["scope"])


def downgrade():
    op.drop_table("research_trials")
    op.drop_table("desk_scans")
