"""orb_controls: operator kill switch for the ORB worker.

Single row (id='global'). The worker reads it before every entry order and every
15 seconds in the risk monitor:
  entries_halted=true     → no new entries; stops and exits keep working
  flatten_requested=true  → block entries and liquidate all ORB positions

Revision ID: 0076_orb_controls
Revises: 0075_orb_signals_index
"""
import sqlalchemy as sa
from alembic import op

revision = "0076_orb_controls"
down_revision = "0075_orb_signals_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "orb_controls",
        sa.Column("id", sa.Text(), primary_key=True, server_default="global"),
        sa.Column("entries_halted", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("flatten_requested", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("updated_by", sa.Text(), nullable=True),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("id = 'global'", name="ck_orb_controls_singleton"),
    )
    op.execute("INSERT INTO orb_controls (id) VALUES ('global') ON CONFLICT DO NOTHING")
    # Grant only when the roles exist — in CI/test environments they are absent.
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'alt_paper_executor') THEN
                GRANT SELECT ON public.orb_controls TO alt_paper_executor;
            END IF;
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'alt_paper_control') THEN
                GRANT SELECT, UPDATE ON public.orb_controls TO alt_paper_control;
            END IF;
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'alt_paper_reader') THEN
                GRANT SELECT ON public.orb_controls TO alt_paper_reader;
            END IF;
        END
        $$
    """)


def downgrade() -> None:
    op.drop_table("orb_controls")
