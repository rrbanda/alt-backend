"""AR-002: immutable rules-only underwriting inputs and signed DAY ticket terms."""

import sqlalchemy as sa
from alembic import op

revision = "0033"
down_revision = "0032"


def upgrade():
    op.add_column("tickets", sa.Column("day_candidate", sa.JSON))
    op.create_table(
        "day_review_preflights",
        sa.Column(
            "run_id", sa.String(64), sa.ForeignKey("strategy_agent_runs.id"), primary_key=True
        ),
        sa.Column("sid", sa.String(64), sa.ForeignKey("signals.id"), primary_key=True),
        sa.Column("risk_id", sa.String(64), sa.ForeignKey("risk_snapshots.id"), nullable=False),
        sa.Column("terms", sa.JSON, nullable=False),
    )
    op.execute(
        "CREATE TRIGGER retain_day_preflight BEFORE UPDATE OR DELETE ON day_review_preflights FOR EACH ROW EXECUTE FUNCTION reject_replay_change()"
    )
    op.execute(
        "CREATE TRIGGER retain_day_terms BEFORE UPDATE OF day_candidate ON tickets FOR EACH ROW WHEN (OLD.day_candidate::text IS DISTINCT FROM NEW.day_candidate::text) EXECUTE FUNCTION reject_replay_change()"
    )


def downgrade():
    op.execute(
        "DO $$ BEGIN IF EXISTS(SELECT 1 FROM day_review_preflights) OR EXISTS(SELECT 1 FROM tickets WHERE day_candidate IS NOT NULL) THEN RAISE EXCEPTION 'Cannot discard day review evidence'; END IF; END $$"
    )
    op.execute("DROP TRIGGER retain_day_terms ON tickets")
    op.drop_table("day_review_preflights")
    op.drop_column("tickets", "day_candidate")
