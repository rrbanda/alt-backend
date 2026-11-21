"""AR-001/002/004: durable next-session handoff and private underwriting references."""

import sqlalchemy as sa
from alembic import op

revision = "0019"
down_revision = "0018"


def upgrade():
    op.create_table(
        "opening_jobs",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("run_id", sa.String(64), sa.ForeignKey("activation_runs.id"), nullable=False),
        sa.Column("signal", sa.String(64), nullable=False),
        sa.Column("event", sa.String(64), nullable=False),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("due", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deadline", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("reason", sa.String(80)),
        sa.Column("ticket_id", sa.String(64), sa.ForeignKey("tickets.id")),
        sa.UniqueConstraint("run_id", "signal"),
        sa.CheckConstraint("due<deadline"),
        sa.CheckConstraint("state IN ('QUEUED','BLOCKED','TICKET_AUTHORIZED')"),
        sa.CheckConstraint("(state='TICKET_AUTHORIZED')=(ticket_id IS NOT NULL)"),
    )
    op.create_index("ix_opening_jobs_due", "opening_jobs", ["due"])
    op.create_table(
        "opening_preflights",
        sa.Column("job_id", sa.String(64), sa.ForeignKey("opening_jobs.id"), primary_key=True),
        sa.Column("risk_id", sa.String(64), sa.ForeignKey("risk_snapshots.id"), nullable=False),
        sa.Column("signal_id", sa.String(64), sa.ForeignKey("signals.id"), nullable=False),
        sa.Column("terms", sa.JSON(), nullable=False),
    )
    op.execute("""CREATE TRIGGER immutable_opening_preflight
                 BEFORE UPDATE OR DELETE ON opening_preflights
                 FOR EACH ROW EXECUTE FUNCTION reject_replay_change()""")


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS(SELECT 1 FROM opening_jobs) THEN RAISE EXCEPTION
               'Cannot discard scheduled decision records'; END IF; END $$""")
    op.drop_table("opening_preflights")
    op.drop_table("opening_jobs")
