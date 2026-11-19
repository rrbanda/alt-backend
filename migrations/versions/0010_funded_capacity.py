"""AR-004: account-bound settled funding, household heat and fee commitment evidence."""

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"


def upgrade():
    op.add_column(
        "risk_snapshots",
        sa.Column("funded_account_id", sa.String(64), sa.ForeignKey("accounts.id")),
    )
    op.add_column("risk_snapshots", sa.Column("funding_evidence_ref", sa.String(256)))
    for table, name in [
        ("risk_snapshots", "settled_cash_usd"),
        ("risk_snapshots", "remaining_heat_usd"),
        ("reservations", "fee_usd"),
    ]:
        op.add_column(table, sa.Column(name, sa.Numeric(38, 18)))
        op.create_check_constraint("ck_" + table + "_" + name, table, f"{name} >= 0")


def downgrade():
    for table, name in [
        ("risk_snapshots", "settled_cash_usd"),
        ("risk_snapshots", "remaining_heat_usd"),
        ("reservations", "fee_usd"),
    ]:
        op.drop_constraint("ck_" + table + "_" + name, table)
        op.drop_column(table, name)
    op.drop_column("risk_snapshots", "funding_evidence_ref")
    op.drop_column("risk_snapshots", "funded_account_id")
