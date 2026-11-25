"""AR-002/004: preserve unique epoch; admit alternative only with matching new consent."""

from alembic import op

revision = "0063_protected_legacy"
down_revision = "0062_target_reprice"


def constraint(versions):
    op.execute("alter table pilot_risk_epochs drop constraint pilot_risk_epochs_check")
    op.execute(f"""alter table pilot_risk_epochs add constraint pilot_risk_epochs_check check(
        issuer='alt_paper_control' and baseline->>'riskEpoch' in ({versions})
        and baseline->>'historyStatus'='INCOMPLETE_UNKNOWN'
        and (baseline->>'native',baseline->>'consent')=(native,consent))""")


def upgrade():
    constraint("'PILOT_RISK_EPOCH_V2','PILOT_RISK_EPOCH_PROTECTED_LEGACY_V1'")


def downgrade():
    constraint("'PILOT_RISK_EPOCH_V2'")
