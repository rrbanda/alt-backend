"""AR-000: durable command replays and manual enrollment provenance."""
from alembic import op
import sqlalchemy as sa

revision = "0005"
down_revision = "0004"


def upgrade():
    op.create_table("participant_decisions",
                    sa.Column("id", sa.String(64), primary_key=True),
                    sa.Column("comparison_id", sa.String(64), sa.ForeignKey("plan_comparisons.id"), unique=True, nullable=False),
                    sa.Column("receipt", sa.JSON(), nullable=False))
    op.add_column("mandates", sa.Column("desk_terms", sa.JSON()))
    op.add_column("accounts", sa.Column("provider", sa.String(256)))
    op.add_column("accounts", sa.Column("method", sa.String(32)))
    op.alter_column("employer_plans", "provider", type_=sa.String(256))
    op.create_table("desk_command_results",
                    sa.Column("binding", sa.String(64), primary_key=True),
                    sa.Column("digest", sa.String(64), nullable=False),
                    sa.Column("result", sa.JSON()))
    op.create_table("participant_sources",
                    sa.Column("id", sa.String(64), primary_key=True),
                    sa.Column("account_id", sa.String(64), sa.ForeignKey("accounts.id"), nullable=False),
                    sa.Column("actor", sa.String(256), nullable=False),
                    sa.Column("kind", sa.String(32), nullable=False),
                    sa.Column("source_date", sa.Date(), nullable=False),
                    sa.Column("filename", sa.String(256), nullable=False),
                    sa.Column("media_type", sa.String(256), nullable=False),
                    sa.Column("digest", sa.String(64), nullable=False),
                    sa.Column("content", sa.LargeBinary(), nullable=False))
    op.create_index("ix_participant_sources_account_id", "participant_sources", ["account_id"])
    op.create_table("participant_import_terms",
                    sa.Column("id", sa.String(64), sa.ForeignKey("book_snapshots.id"), primary_key=True),
                    sa.Column("rows", sa.JSON(), nullable=False),
                    sa.Column("base", sa.String(64)),
                    sa.Column("source_ref", sa.String(64), sa.ForeignKey("participant_sources.id"), nullable=False),
                    sa.Column("observed", sa.Date(), nullable=False))


def downgrade():
    op.drop_table("participant_decisions")
    op.drop_column("mandates", "desk_terms")
    op.drop_table("participant_import_terms")
    op.drop_table("participant_sources")
    op.drop_table("desk_command_results")
    op.alter_column("employer_plans", "provider", type_=sa.String(128))
    op.drop_column("accounts", "method")
    op.drop_column("accounts", "provider")
