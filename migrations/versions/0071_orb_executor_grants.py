"""orb_executor_grants: grant INSERT on new ORB dashboard tables to alt_paper_executor.

Migrations 0069 and 0070 added orb_premarket_scans and orb_sessions.session_stats
but did not grant INSERT to alt_paper_executor, causing permission errors when the
orb-worker tries to persist pre-market scan data and session stats.

Revision ID: 0071_orb_executor_grants
"""
from alembic import op

revision = "0071_orb_executor_grants"
down_revision = "0070_orb_universe_source"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Grant only when the role exists — in CI/test environments the role is absent.
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'alt_paper_executor') THEN
                GRANT SELECT, INSERT ON public.orb_premarket_scans TO alt_paper_executor;
            END IF;
        END
        $$
    """)


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'alt_paper_executor') THEN
                REVOKE INSERT ON public.orb_premarket_scans FROM alt_paper_executor;
            END IF;
        END
        $$
    """)
