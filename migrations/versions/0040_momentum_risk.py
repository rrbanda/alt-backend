"""AR-004: account-bound minute history and immutable risk observations."""

import sqlalchemy as sa
from alembic import op

revision = "0040"
down_revision = "0039"


def upgrade():
    op.create_table(
        "momentum_equity_days",
        sa.Column("scope", sa.String(256), primary_key=True),
        sa.Column("account_id", sa.String(64), sa.ForeignKey("accounts.id"), primary_key=True),
        sa.Column("session", sa.Date, primary_key=True),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("body", sa.JSON, nullable=False),
    )
    op.create_table(
        "momentum_risk_reads",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), index=True, nullable=False),
        sa.Column("account_id", sa.String(64), sa.ForeignKey("accounts.id"), nullable=False),
        sa.Column("body", sa.JSON, nullable=False),
    )
    for table in ("momentum_equity_days", "momentum_risk_reads"):
        op.execute(
            f"CREATE TRIGGER retain_{table} BEFORE UPDATE OR DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION reject_replay_change()"
        )


def downgrade():
    for table in ("momentum_risk_reads", "momentum_equity_days"):
        op.execute(
            f"DO $$ BEGIN IF EXISTS(SELECT 1 FROM {table}) THEN RAISE EXCEPTION 'Retain account risk history'; END IF; END $$"
        )
        op.drop_table(table)
