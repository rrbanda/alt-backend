"""AR-005/007: immutable statement-based comparisons."""

import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"


def upgrade():
    op.create_table(
        "wealth_decisions",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("actor", sa.String(256), nullable=False),
        sa.Column("mode", sa.String(8), nullable=False),
        sa.Column("record", sa.JSON(), nullable=False),
    )
    op.execute("""CREATE TRIGGER immutable_wealth_decision BEFORE UPDATE OR DELETE ON wealth_decisions
                  FOR EACH ROW EXECUTE FUNCTION reject_replay_change()""")


def downgrade():
    op.drop_table("wealth_decisions")
