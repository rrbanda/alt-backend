"""AR-002/004: separate local CLI grant term. No existing grant changes duration."""

from alembic import op

revision = "0046"
down_revision = "0045"


def upgrade():
    # PostgreSQL row locks require UPDATE privilege on at least one column.
    # The executor must never have UPDATE on account binding or gate state.
    for table in ("trading_gates", "accounts"):
        op.execute(f"""ALTER TABLE {table} ADD COLUMN executor_lock boolean
            NOT NULL DEFAULT false CHECK (executor_lock=false)""")
    op.execute("""ALTER TABLE standing_grants ADD COLUMN term text NOT NULL DEFAULT 'SEVEN_DAYS',
        DROP CONSTRAINT standing_grants_check, ALTER COLUMN expires DROP NOT NULL""")
    op.execute("""ALTER TABLE standing_grants ADD CONSTRAINT ck_standing_duration CHECK(
        (term='SEVEN_DAYS' AND expires IS NOT NULL AND expires-issued=interval '168 hours')
        OR (term='OWNER_CLI_UNTIL_DISABLED' AND expires IS NULL
            AND policy->>'profile' IS NOT DISTINCT FROM 'ALT_MOM_BACKEND_PAPER_V1'))""")


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS(SELECT 1 FROM standing_grants WHERE term<>'SEVEN_DAYS')
        THEN RAISE EXCEPTION 'Preserve backend owner authority history'; END IF; END $$""")
    op.execute("""ALTER TABLE standing_grants DROP CONSTRAINT ck_standing_duration,
        ALTER COLUMN expires SET NOT NULL,DROP COLUMN term,
        ADD CONSTRAINT standing_grants_check CHECK(expires-issued=interval '168 hours')""")
    for table in ("trading_gates", "accounts"):
        op.execute(f"ALTER TABLE {table} DROP COLUMN executor_lock")
