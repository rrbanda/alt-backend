"""AR-002: bind the existing unrelated inventory in a shared-account test."""

import sqlalchemy as sa
from alembic import op

revision = "0024"
down_revision = "0023"


def upgrade():
    op.add_column("tickets", sa.Column("inventory_digest", sa.String(64)))


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS (SELECT 1 FROM tickets WHERE inventory_digest IS NOT NULL)
        THEN RAISE EXCEPTION 'Cannot discard signed inventory'; END IF; END $$""")
    op.drop_column("tickets", "inventory_digest")
