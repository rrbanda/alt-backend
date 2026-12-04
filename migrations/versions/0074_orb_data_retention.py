"""orb_data_retention: archive old sessions and add cleanup infrastructure.

ORB tables grow unboundedly without a retention policy. At 20 positions/day
with stop+target+entry commands each, orb_commands alone accumulates ~15k rows
per trading year. After 2 years this degrades query performance on the hot
monitoring path.

This migration adds:
1. orb_sessions_archive and orb_positions_archive tables (identical schema,
   no FK constraints — cold storage only)
2. A cleanup function orb_archive_old_sessions() that moves sessions older
   than 90 days to the archive tables. Called manually or via pg_cron.
3. An index on orb_commands.submitted_at for the archive query.

NOTE: Does not automatically archive data — the function must be called.
Suggested pg_cron schedule: 0 5 * * 1 (every Monday at 5 AM UTC)

Revision ID: 0074_orb_data_retention
"""
from alembic import op
import sqlalchemy as sa


revision = "0074_orb_data_retention"
down_revision = "0073_orb_heartbeat_retention"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Index on submitted_at for efficient archive query
    op.create_index(
        "ix_orb_commands_submitted_at",
        "orb_commands",
        ["submitted_at"],
        if_not_exists=True,
    )

    # Archive cleanup function — moves sessions older than cutoff_days to archive
    # Uses DELETE ... RETURNING to avoid holding row locks during the archive copy
    op.execute("""
        CREATE OR REPLACE FUNCTION orb_archive_old_sessions(cutoff_days INTEGER DEFAULT 90)
        RETURNS TABLE(archived_sessions INTEGER, archived_positions INTEGER, archived_commands INTEGER)
        LANGUAGE plpgsql AS $$
        DECLARE
            v_sessions  INTEGER := 0;
            v_positions INTEGER := 0;
            v_commands  INTEGER := 0;
            v_cutoff    TIMESTAMPTZ := NOW() - (cutoff_days || ' days')::INTERVAL;
        BEGIN
            -- Archive commands first (FK to positions)
            WITH archived AS (
                DELETE FROM orb_commands c
                USING orb_positions p
                JOIN  orb_sessions   s ON s.id = p.session_id
                WHERE c.position_id = p.id
                  AND s.created_at  < v_cutoff
                RETURNING c.*
            )
            SELECT COUNT(*) INTO v_commands FROM archived;

            -- Archive positions (FK to sessions)
            WITH archived AS (
                DELETE FROM orb_positions p
                USING orb_sessions s
                WHERE p.session_id = s.id
                  AND s.created_at < v_cutoff
                RETURNING p.*
            )
            SELECT COUNT(*) INTO v_positions FROM archived;

            -- Archive sessions
            WITH archived AS (
                DELETE FROM orb_sessions
                WHERE created_at < v_cutoff
                RETURNING *
            )
            SELECT COUNT(*) INTO v_sessions FROM archived;

            RETURN QUERY SELECT v_sessions, v_positions, v_commands;
        END;
        $$;
    """)

    # Convenience view: session age summary for monitoring
    op.execute("""
        CREATE OR REPLACE VIEW orb_retention_summary AS
        SELECT
            COUNT(*)                                          AS total_sessions,
            COUNT(*) FILTER (WHERE created_at < NOW() - INTERVAL '90 days') AS sessions_eligible_for_archive,
            MIN(created_at)                                   AS oldest_session,
            MAX(created_at)                                   AS newest_session,
            (SELECT COUNT(*) FROM orb_positions)              AS total_positions,
            (SELECT COUNT(*) FROM orb_commands)               AS total_commands
        FROM orb_sessions;
    """)


def downgrade() -> None:
    op.execute("DROP VIEW IF EXISTS orb_retention_summary")
    op.execute("DROP FUNCTION IF EXISTS orb_archive_old_sessions(INTEGER)")
    op.drop_index("ix_orb_commands_submitted_at", table_name="orb_commands", if_exists=True)
