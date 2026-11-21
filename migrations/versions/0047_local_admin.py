"""Allow a distinct Paper admin grant without converting existing grants."""

from alembic import op

revision = "0047"
down_revision = "0046"

BASE = """(term='SEVEN_DAYS' AND expires IS NOT NULL AND expires-issued=interval '168 hours')
    OR (term='OWNER_CLI_UNTIL_DISABLED' AND expires IS NULL
        AND policy->>'profile' IS NOT DISTINCT FROM 'ALT_MOM_BACKEND_PAPER_V1')"""
ADMIN = """ OR (term='LOCAL_ADMIN_UNTIL_STOPPED' AND expires IS NULL AND
    policy @> '{"profile":"ALT_MOM_LOCAL_ADMIN_PAPER_V1","mode":"PAPER",
        "issuerChannel":"LOCAL_PODMAN_ADMIN","brokerEndpoint":"https://paper-api.alpaca.markets"}'::jsonb)"""


def constraint(expr):
    op.execute("ALTER TABLE standing_grants DROP CONSTRAINT ck_standing_duration")
    op.execute(
        "ALTER TABLE standing_grants ADD CONSTRAINT ck_standing_duration CHECK(" + expr + ")"
    )


def upgrade():
    constraint(BASE + ADMIN)


def downgrade():
    # Validation of the old constraint refuses rollback if any admin record exists.
    constraint(BASE)
