"""AR-002: freeze prospective day execution policy candidate independently of its finding."""

import sqlalchemy as sa
from alembic import op

revision = "0031"
down_revision = "0030"


def upgrade():
    op.add_column("strategy_evaluations", sa.Column("day_handoff", sa.JSON))
    op.execute("""CREATE FUNCTION protect_day_handoff() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN IF OLD.day_handoff IS NOT NULL AND OLD.day_handoff::text IS DISTINCT FROM NEW.day_handoff::text
    THEN RAISE EXCEPTION 'Day handoff is immutable'; END IF; RETURN NEW; END $$""")
    op.execute("""CREATE TRIGGER immutable_day_handoff BEFORE UPDATE ON strategy_evaluations
       FOR EACH ROW EXECUTE FUNCTION protect_day_handoff()""")


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS(SELECT 1 FROM strategy_evaluations WHERE day_handoff IS NOT NULL)
              THEN RAISE EXCEPTION 'Cannot discard day handoff evidence'; END IF; END $$""")
    op.execute("DROP TRIGGER immutable_day_handoff ON strategy_evaluations")
    op.execute("DROP FUNCTION protect_day_handoff()")
    op.drop_column("strategy_evaluations", "day_handoff")
