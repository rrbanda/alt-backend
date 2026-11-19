"""AR-007: owner- and mode-bound decision conversations; preserve legacy rows."""

from alembic import op
import sqlalchemy as sa

revision = "0007"
down_revision = "0006"


def upgrade():
    op.add_column("chat_threads", sa.Column("actor", sa.String(256)))
    op.add_column("chat_threads", sa.Column("mode", sa.String(8)))
    op.add_column(
        "chat_threads",
        sa.Column("decision_id", sa.String(64), sa.ForeignKey("decision_replays.id")),
    )
    op.add_column("chat_messages", sa.Column("decision_revision", sa.Integer()))
    op.add_column("chat_messages", sa.Column("citations", sa.JSON()))


def downgrade():
    for table, columns in [
        ("chat_messages", ["citations", "decision_revision"]),
        ("chat_threads", ["decision_id", "mode", "actor"]),
    ]:
        for column in columns:
            op.drop_column(table, column)
