"""AR-002: preserve signed broker-balance terms for independent paper tests."""

import sqlalchemy as sa
from alembic import op

revision = "0025"
down_revision = "0024"


def upgrade():
    op.add_column("tickets", sa.Column("broker_balance_terms", sa.Text()))


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS (SELECT 1 FROM tickets WHERE broker_balance_terms IS NOT NULL)
        THEN RAISE EXCEPTION 'Cannot discard signed funding basis'; END IF; END $$""")
    op.drop_column("tickets", "broker_balance_terms")
