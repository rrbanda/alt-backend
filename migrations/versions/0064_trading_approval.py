"""Add trading_approval table for API-controlled trading on/off gate.

Revision ID: 0064
Revises: 0063_protected_legacy
"""

from alembic import op
import sqlalchemy as sa

revision = "0064_trading_approval"
down_revision = "0063_protected_legacy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "trading_approval",
        sa.Column("scope", sa.String(256), primary_key=True),
        sa.Column("approved", sa.Boolean(), nullable=False, server_default="true"),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("updated_by", sa.String(256), nullable=True),
    )
    # All authenticated roles may read the approval state (checked on every entry attempt).
    op.execute("grant select on trading_approval to public")
    # Only the API role (enable/disable endpoints) and executor role (startup-grant initial
    # state) may write it. Use DO block: roles may not exist in test/CI environments.
    op.execute("""
        do $$
        begin
            if exists (select 1 from pg_roles where rolname = 'alt_paper_reader') then
                grant insert, update on trading_approval to alt_paper_reader;
            end if;
            if exists (select 1 from pg_roles where rolname = 'alt_paper_executor') then
                grant insert, update on trading_approval to alt_paper_executor;
            end if;
        end
        $$
    """)


def downgrade() -> None:
    op.drop_table("trading_approval")
