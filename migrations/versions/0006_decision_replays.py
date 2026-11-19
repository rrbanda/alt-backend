"""Read-only replay artifacts, independent of live tickets and reservations."""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"


def upgrade():
    op.create_table(
        "decision_replays",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("actor", sa.String(256), nullable=False),
        sa.Column("mode", sa.String(8), nullable=False),
        sa.Column("packet", sa.JSON(), nullable=False),
        sa.Column("verdict", sa.JSON(), nullable=False),
    )
    op.execute("""CREATE FUNCTION reject_replay_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'Decision replay is immutable'; END; $$""")
    op.execute("""CREATE TRIGGER immutable_decision_replay BEFORE UPDATE OR DELETE ON decision_replays
                  FOR EACH ROW EXECUTE FUNCTION reject_replay_change()""")


def downgrade():
    op.drop_table("decision_replays")
    op.execute("DROP FUNCTION reject_replay_change()")
