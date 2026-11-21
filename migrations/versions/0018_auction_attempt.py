"""AR-002/003: retain per-stop cancellation and per-entry closing-auction claims."""

import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"


def upgrade():
    op.create_table(
        "auction_attempts",
        sa.Column("id", sa.String(48), primary_key=True),
        sa.Column("leg_id", sa.String(64), sa.ForeignKey("managed_entries.leg_id"), nullable=False),
        sa.Column("terms", sa.JSON(), nullable=False),
    )
    op.create_index("ix_auction_attempts_leg_id", "auction_attempts", ["leg_id"])
    op.execute("""CREATE TRIGGER immutable_auction_claim BEFORE UPDATE OR DELETE ON auction_attempts
                  FOR EACH ROW EXECUTE FUNCTION reject_replay_change()""")


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS (SELECT 1 FROM auction_attempts) THEN
                RAISE EXCEPTION 'Cannot discard closing auction attempts'; END IF; END $$""")
    op.drop_table("auction_attempts")
