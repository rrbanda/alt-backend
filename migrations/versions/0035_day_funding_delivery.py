"""AR-002/004: durable breakout-to-accounting delivery claim."""

import sqlalchemy as sa
from alembic import op

revision = "0035"
down_revision = "0034"


def upgrade():
    op.create_table(
        "day_funding_deliveries",
        sa.Column(
            "run_id", sa.String(64), sa.ForeignKey("strategy_agent_runs.id"), primary_key=True
        ),
        sa.Column("sid", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("deadline", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(96)),
        sa.Column("started", sa.DateTime(timezone=True)),
        sa.Column("finished", sa.DateTime(timezone=True)),
        sa.Column("ticket_id", sa.String(64), sa.ForeignKey("tickets.id")),
        sa.CheckConstraint("state in ('QUEUED','CLAIMED','BLOCKED','EXPIRED','READY')"),
    )
    op.create_index("ix_day_funding_due", "day_funding_deliveries", ["scope", "state", "deadline"])


def downgrade():
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM day_funding_deliveries) THEN RAISE EXCEPTION 'Cannot discard funding delivery history'; END IF; END $$"
    )
    op.drop_table("day_funding_deliveries")
