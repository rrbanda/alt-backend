"""AR-002: distinguish authorized DAY delivery from a reviewable ticket."""

from alembic import op

revision = "0036"
down_revision = "0035"


def constraint(states):
    op.execute(
        "ALTER TABLE day_funding_deliveries DROP CONSTRAINT day_funding_deliveries_state_check"
    )
    op.create_check_constraint(
        "day_funding_deliveries_state_check", "day_funding_deliveries", f"state in ({states})"
    )


def upgrade():
    constraint("'QUEUED','CLAIMED','BLOCKED','EXPIRED','READY','AUTHORIZED'")


def downgrade():
    constraint("'QUEUED','CLAIMED','BLOCKED','EXPIRED','READY'")
