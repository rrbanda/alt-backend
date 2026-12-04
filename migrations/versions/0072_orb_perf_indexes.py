"""orb_perf_indexes: add missing indexes and CHECK constraints on hot-query columns.

The monitoring loop queries orb_positions by broker_order_id and stop_order_id on
every trade-update event and every 30-second reconciliation cycle. Without indexes
these are full table scans. Similarly, orb_commands is queried by position_id on
every reconcile_position call.

Also adds CHECK constraints to enforce valid state values and positive quantities,
preventing silent data corruption from application bugs.

Revision ID: 0072_orb_perf_indexes
"""
from alembic import op

revision = "0072_orb_perf_indexes"
down_revision = "0071_orb_executor_grants"
branch_labels = None
depends_on = None

_STATE_CONSTRAINT = (
    "state IN ("
    "'RESERVED','SUBMITTED','PROTECTED','RECOVERING',"
    "'EXITING','CLOSED','CANCELED','REJECTED'"
    ")"
)


def upgrade() -> None:
    # --- Indexes on orb_positions hot-query columns ---
    op.create_index(
        "ix_orb_positions_broker_order_id",
        "orb_positions",
        ["broker_order_id"],
        if_not_exists=True,
    )
    op.create_index(
        "ix_orb_positions_stop_order_id",
        "orb_positions",
        ["stop_order_id"],
        if_not_exists=True,
    )

    # --- Indexes on orb_commands ---
    op.create_index(
        "ix_orb_commands_position_id",
        "orb_commands",
        ["position_id"],
        if_not_exists=True,
    )
    # Composite index covers the common query:
    # WHERE position_id=:pid AND command_type IN ('STOP','TARGET')
    op.create_index(
        "ix_orb_commands_pid_type",
        "orb_commands",
        ["position_id", "command_type"],
        if_not_exists=True,
    )

    # --- CHECK constraints for data integrity ---
    # Wrap in DO $$ so the migration succeeds even if the constraint already exists
    # (idempotent — safe to run multiple times).
    op.execute("""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'ck_orb_positions_qty_positive'
            ) THEN
                ALTER TABLE orb_positions
                    ADD CONSTRAINT ck_orb_positions_qty_positive
                    CHECK (planned_quantity > 0 AND actual_quantity >= 0);
            END IF;
        END
        $$
    """)

    op.execute("""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'ck_orb_positions_state'
            ) THEN
                ALTER TABLE orb_positions
                    ADD CONSTRAINT ck_orb_positions_state
                    CHECK (state IN (
                        'RESERVED','SUBMITTED','PROTECTED','RECOVERING',
                        'EXITING','CLOSED','CANCELED','REJECTED'
                    ));
            END IF;
        END
        $$
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE orb_positions
        DROP CONSTRAINT IF EXISTS ck_orb_positions_state
    """)
    op.execute("""
        ALTER TABLE orb_positions
        DROP CONSTRAINT IF EXISTS ck_orb_positions_qty_positive
    """)
    op.drop_index("ix_orb_commands_pid_type", table_name="orb_commands", if_exists=True)
    op.drop_index("ix_orb_commands_position_id", table_name="orb_commands", if_exists=True)
    op.drop_index("ix_orb_positions_stop_order_id", table_name="orb_positions", if_exists=True)
    op.drop_index("ix_orb_positions_broker_order_id", table_name="orb_positions", if_exists=True)
