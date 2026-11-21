"""AR-001/004: do not fabricate an earnings measurement for a DAY breakout."""

from alembic import op

revision = "0034"
down_revision = "0033"


def upgrade():
    op.create_check_constraint(
        "ck_sue_except_day_breakout",
        "signals",
        "sue IS NOT NULL OR session_window='ORB_RANGE_STOP_15M_V1'",
    )
    op.alter_column("signals", "sue", nullable=True)


def downgrade():
    op.alter_column("signals", "sue", nullable=False)
    op.drop_constraint("ck_sue_except_day_breakout", "signals", type_="check")
