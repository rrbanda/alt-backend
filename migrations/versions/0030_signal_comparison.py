"""AR-006: time terminal decisions and retain measured quote-replay outcomes."""

import sqlalchemy as sa
from alembic import op

revision = "0030"
down_revision = "0029"


def upgrade():
    op.add_column("strategy_evaluations", sa.Column("decided_at", sa.DateTime(timezone=True)))
    op.add_column("strategy_evaluations", sa.Column("comparison", sa.JSON))
    op.execute("""CREATE FUNCTION stamp_eval_terminal() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP='UPDATE' AND OLD.comparison IS NOT NULL AND
        OLD.comparison::text IS DISTINCT FROM NEW.comparison::text THEN
        RAISE EXCEPTION 'Frozen comparison'; END IF;
      IF TG_OP='INSERT' OR OLD.status IN ('QUEUED','DISPATCHED') THEN
        IF NEW.status NOT IN ('QUEUED','DISPATCHED') THEN NEW.decided_at=clock_timestamp(); END IF;
      END IF;
      RETURN NEW; END $$""")
    op.execute("""CREATE TRIGGER stamp_strategy_decision BEFORE INSERT OR UPDATE ON strategy_evaluations
        FOR EACH ROW EXECUTE FUNCTION stamp_eval_terminal()""")


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS(SELECT 1 FROM strategy_evaluations
        WHERE decided_at IS NOT NULL OR comparison IS NOT NULL) THEN RAISE EXCEPTION
        'Cannot discard decision evidence'; END IF; END $$""")
    op.execute("DROP TRIGGER stamp_strategy_decision ON strategy_evaluations")
    op.execute("DROP FUNCTION stamp_eval_terminal()")
    op.drop_column("strategy_evaluations", "comparison")
    op.drop_column("strategy_evaluations", "decided_at")
