"""AR-004: prevent historical partial paper syncs from serving as authoritative funding."""
from alembic import op

revision = "0011"
down_revision = "0010"


def upgrade():
    # Those specific receipts recorded account cash and an assumed heat budget.
    # Retain source/receipt for audit; NULL makes the underwriting gates fail closed.
    op.execute("""
        UPDATE risk_snapshots AS s SET settled_cash_usd=NULL, remaining_heat_usd=NULL
        FROM reconciliations AS r WHERE s.funding_evidence_ref=r.id
        AND s.scope=r.scope AND s.funded_account_id=r.account_id
        AND r.result IS NOT NULL AND r.result LIKE '%ALPACA_PAPER%'
    """)


def downgrade():
    # Unknown settlement cannot be reconstructed by downgrading.
    pass
