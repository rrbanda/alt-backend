"""AR-006 registered chronological research windows."""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"


def upgrade():
    op.create_table(
        "registered_research_windows",
        sa.Column("id", sa.String(64), primary_key=True),
        *[
            sa.Column(k, sa.String(n), nullable=False)
            for k, n in [
                ("scope", 256),
                ("mode", 8),
                ("registry_id", 256),
                ("dataset", 64),
                ("phase", 32),
            ]
        ],
        sa.Column("terms", sa.JSON(), nullable=False),
        sa.UniqueConstraint("scope", "mode", "dataset", name="uq_registered_dataset"),
        sa.UniqueConstraint("scope", "mode", "registry_id", name="uq_registered_name"),
    )
    op.execute("""CREATE TRIGGER immutable_registered_window BEFORE UPDATE OR DELETE
        ON registered_research_windows FOR EACH ROW EXECUTE FUNCTION reject_replay_change()""")


def downgrade():
    op.drop_table("registered_research_windows")
