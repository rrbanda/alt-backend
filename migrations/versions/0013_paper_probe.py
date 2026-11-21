"""AR-002/BT1: one immutable conformance send claim per native paper account."""

import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012"


def upgrade():
    op.create_table(
        "paper_probe_claims",
        sa.Column("binding", sa.String(64), primary_key=True),
        sa.Column("client_ref", sa.String(48), unique=True, nullable=False),
        sa.Column("terms", sa.JSON(), nullable=False),
        sa.Column("signature", sa.String(128), nullable=False),
    )
    op.execute("""CREATE TRIGGER immutable_probe BEFORE UPDATE OR DELETE ON paper_probe_claims
                  FOR EACH ROW EXECUTE FUNCTION reject_replay_change()""")


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS (SELECT 1 FROM paper_probe_claims) THEN
                 RAISE EXCEPTION 'Cannot discard paper dispatch history'; END IF; END $$""")
    op.drop_table("paper_probe_claims")
