"""AR-001: immutable daily stock discovery receipts."""

import sqlalchemy as sa
from alembic import op

revision = "0026"
down_revision = "0025"


def upgrade():
    op.create_table(
        "day_universes",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("version", sa.String(64), nullable=False),
        sa.Column("day", sa.Date, nullable=False),
        sa.Column("observed", sa.DateTime(timezone=True), nullable=False),
        sa.Column("captured", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source_count", sa.Integer, nullable=False),
        sa.Column("members", sa.JSON, nullable=False),
        sa.UniqueConstraint("scope", "version", "day"),
    )
    op.execute("""CREATE TRIGGER immutable_day_universe BEFORE UPDATE OR DELETE ON day_universes
        FOR EACH ROW EXECUTE FUNCTION reject_replay_change()""")


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS(SELECT 1 FROM day_universes) THEN
        RAISE EXCEPTION 'Cannot discard daily universe receipts'; END IF; END $$""")
    op.drop_table("day_universes")
