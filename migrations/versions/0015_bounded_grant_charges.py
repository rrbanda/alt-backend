"""AR-002/004: atomic, event-deduplicated consumption of bounded paper grants."""

import sqlalchemy as sa
from alembic import op

revision = "0015"
down_revision = "0014"


def upgrade():
    op.add_column("risk_snapshots", sa.Column("gross_exposure_usd", sa.Numeric(38, 18)))
    op.create_check_constraint(
        "ck_risk_gross_exposure", "risk_snapshots", "gross_exposure_usd >= 0"
    )
    op.create_table(
        "strategy_grant_charges",
        sa.Column("ticket_id", sa.String(64), sa.ForeignKey("tickets.id"), primary_key=True),
        sa.Column("event_key", sa.String(64), unique=True, nullable=False),
        sa.Column(
            "activation_id", sa.String(64), sa.ForeignKey("strategy_activations.id"), nullable=False
        ),
        sa.Column("grant_digest", sa.String(64), nullable=False),
        sa.Column("charged_usd", sa.Numeric(38, 18), nullable=False),
        sa.CheckConstraint("charged_usd > 0", name="ck_grant_charge_positive"),
    )
    op.create_index(
        "ix_strategy_grant_charges_grant_digest", "strategy_grant_charges", ["grant_digest"]
    )
    op.execute("""CREATE TRIGGER immutable_grant_charge BEFORE UPDATE OR DELETE ON strategy_grant_charges
                  FOR EACH ROW EXECUTE FUNCTION reject_replay_change()""")


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS (SELECT 1 FROM strategy_grant_charges) THEN
                  RAISE EXCEPTION 'Cannot drop consumed grants'; END IF; END $$""")
    op.drop_table("strategy_grant_charges")
    op.drop_column("risk_snapshots", "gross_exposure_usd")
