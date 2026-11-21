"""AR-002/003: recover parent, linked groups and close claims across sessions."""

import sqlalchemy as sa
from alembic import op

revision = "0038"
down_revision = "0037"


def upgrade():
    op.create_table(
        "momentum_run_positions",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False, index=True),
        sa.Column("account_id", sa.String(64), sa.ForeignKey("accounts.id"), nullable=False),
        sa.Column("terms", sa.JSON, nullable=False),
        sa.Column("state", sa.String(64), nullable=False),
        sa.Column("observation", sa.JSON),
    )
    op.create_table(
        "momentum_writes",
        sa.Column("id", sa.String(48), primary_key=True),
        sa.Column(
            "position_id",
            sa.String(64),
            sa.ForeignKey("momentum_run_positions.id"),
            index=True,
            nullable=False,
        ),
        sa.Column("command", sa.JSON, nullable=False),
    )
    op.execute(
        "CREATE TRIGGER retain_mom_write BEFORE UPDATE OR DELETE ON momentum_writes FOR EACH ROW EXECUTE FUNCTION reject_replay_change()"
    )
    op.execute(
        "CREATE TRIGGER retain_mom_plan BEFORE UPDATE OF terms,id,scope,account_id ON momentum_run_positions FOR EACH ROW EXECUTE FUNCTION reject_replay_change()"
    )
    op.create_table(
        "momentum_worker_observations",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column(
            "position_id",
            sa.String(64),
            sa.ForeignKey("momentum_run_positions.id"),
            index=True,
            nullable=False,
        ),
        sa.Column("receipt", sa.JSON, nullable=False),
    )
    op.execute(
        "CREATE TRIGGER retain_mom_observation BEFORE UPDATE OR DELETE ON momentum_worker_observations FOR EACH ROW EXECUTE FUNCTION reject_replay_change()"
    )


def downgrade():
    op.drop_table("momentum_worker_observations")
    op.execute(
        "DO $$ BEGIN IF EXISTS(SELECT 1 FROM momentum_run_positions) THEN RAISE EXCEPTION 'Preserve broker history'; END IF; END $$"
    )
    op.drop_table("momentum_writes")
    op.drop_table("momentum_run_positions")
