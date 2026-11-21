"""AR-001: optional source diagnostic; prior evaluation causes remain unknown."""

import sqlalchemy as sa
from alembic import op

revision = "0028"
down_revision = "0027"


def upgrade():
    op.add_column("strategy_evaluations", sa.Column("news_review", sa.JSON))


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS (SELECT 1 FROM strategy_evaluations
        WHERE news_review IS NOT NULL AND news_review::text <> 'null') THEN
        RAISE EXCEPTION 'Cannot discard observed news diagnostics'; END IF; END $$""")
    op.drop_column("strategy_evaluations", "news_review")
