"""AR-002: retain full registered strategy identities on underwritten tickets."""

from alembic import op
import sqlalchemy as sa

revision = "0017"
down_revision = "0016"


def resize(old, new):
    for table, column in (("strategies", "version"), ("tickets", "strategy_version")):
        op.alter_column(table, column, existing_type=sa.String(old), type_=sa.String(new))


def upgrade():
    resize(32, 128)


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS (SELECT 1 FROM strategies WHERE length(version)>32)
            OR EXISTS (SELECT 1 FROM tickets WHERE length(strategy_version)>32) THEN
            RAISE EXCEPTION 'Cannot truncate registered strategy identity'; END IF; END $$""")
    resize(128, 32)
