"""AR-001/006: immutable baseline and durable evaluation outbox."""

import sqlalchemy as sa
from alembic import op

revision = "0027"
down_revision = "0026"


def upgrade():
    op.create_table(
        "strategy_agent_runs",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column(
            "activation", sa.String(64), sa.ForeignKey("strategy_activations.id"), nullable=False
        ),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("slot", sa.DateTime(timezone=True), nullable=False),
        sa.Column("baseline", sa.JSON, nullable=False),
        sa.UniqueConstraint("activation", "revision", "slot"),
    )
    op.create_index(
        "ix_strategy_agent_run_slot", "strategy_agent_runs", ["activation", "revision", "slot"]
    )
    op.execute(
        "CREATE TRIGGER immutable_agent_run BEFORE UPDATE OR DELETE ON strategy_agent_runs FOR EACH ROW EXECUTE FUNCTION reject_replay_change()"
    )
    op.create_table(
        "strategy_evaluations",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("run", sa.String(64), sa.ForeignKey("strategy_agent_runs.id"), nullable=False),
        sa.Column("signal", sa.String(64), nullable=False),
        sa.Column("packet", sa.JSON, nullable=False),
        sa.Column("expires", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("claimed", sa.Boolean, nullable=False),
        sa.Column("finding", sa.JSON),
        sa.Column("reason", sa.String(100)),
        sa.UniqueConstraint("run", "signal"),
    )
    op.create_index("ix_strategy_agent_dispatch", "strategy_evaluations", ["status", "expires"])


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS (SELECT 1 FROM strategy_agent_runs) THEN RAISE EXCEPTION
        'Cannot discard strategy run history'; END IF; END $$""")
    op.drop_table("strategy_evaluations")
    op.drop_table("strategy_agent_runs")
