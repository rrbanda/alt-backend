"""AR-006: prospective receipt times; leave historical unknowns null."""

from alembic import op
import sqlalchemy as sa

revision = "0032"
down_revision = "0031"


def upgrade():
    for col in ("news_ready_at", "claimed_at"):
        op.add_column("strategy_evaluations", sa.Column(col, sa.DateTime(timezone=True)))
    op.execute("""CREATE FUNCTION protect_selection_clocks() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN IF OLD.news_ready_at IS DISTINCT FROM NEW.news_ready_at OR
      (OLD.claimed_at IS NOT NULL AND OLD.claimed_at IS DISTINCT FROM NEW.claimed_at) OR
      (OLD.claimed_at IS NULL AND NEW.claimed_at IS NOT NULL AND (OLD.claimed OR NOT NEW.claimed))
    THEN RAISE EXCEPTION 'Cannot rewrite selection clock'; END IF; RETURN NEW; END $$""")
    op.execute("""CREATE TRIGGER immutable_selection_clocks BEFORE UPDATE ON strategy_evaluations
      FOR EACH ROW EXECUTE FUNCTION protect_selection_clocks()""")


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS(SELECT 1 FROM strategy_evaluations WHERE news_ready_at IS NOT NULL
      OR claimed_at IS NOT NULL) THEN RAISE EXCEPTION 'Cannot discard selection evidence'; END IF; END $$""")
    op.execute("DROP TRIGGER immutable_selection_clocks ON strategy_evaluations")
    op.execute("DROP FUNCTION protect_selection_clocks()")
    for col in ("claimed_at", "news_ready_at"):
        op.drop_column("strategy_evaluations", col)
