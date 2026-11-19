"""Retain attributable, source-specific payroll adjudication revisions (AR-005)."""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "plan_balance_values",
        sa.Column(
            "snapshot_id", sa.String(64), sa.ForeignKey("book_snapshots.id"), primary_key=True
        ),
        sa.Column("plan_id", sa.String(64), sa.ForeignKey("employer_plans.id"), primary_key=True),
        sa.Column("menu_ref", sa.String(256), primary_key=True),
        sa.Column("fund_id", sa.String(128), primary_key=True),
        sa.Column("asset_class", sa.String(64), nullable=False),
        sa.Column("market_value_usd", sa.Numeric(38, 18), nullable=False),
    )
    op.create_table(
        "plan_comparisons",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("plan_id", sa.String(64), sa.ForeignKey("employer_plans.id"), nullable=False),
        sa.Column("actor", sa.String(256), nullable=False),
        sa.Column("intent_key", sa.String(128), nullable=False),
        sa.Column("input_digest", sa.String(64), nullable=False),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.UniqueConstraint("plan_id", "actor", "intent_key", name="uq_plan_comparison_command"),
    )
    for name, size in (("source_code", 128), ("evidence_ref", 256), ("evidence_kind", 32)):
        op.add_column("plan_elections", sa.Column(name, sa.String(size)))
    op.add_column(
        "plan_elections",
        sa.Column("provider_accepted", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.drop_constraint("uq_plan_election", "plan_elections", type_="unique")
    op.create_unique_constraint(
        "uq_plan_election_record",
        "plan_elections",
        [
            "plan_id",
            "participant_type",
            "source_code",
            "evidence_ref",
            "fund_id",
        ],
    )
    for name, typ in (
        ("payroll_date", sa.Date()),
        ("revision", sa.Integer()),
        ("source_code", sa.String(128)),
        ("evidence_kind", sa.String(32)),
        ("evidence_ref", sa.String(256)),
        ("input_digest", sa.String(64)),
        ("election_ref", sa.String(256)),
        ("reason_code", sa.String(64)),
        ("expected_usd", sa.JSON()),
        ("observed_usd", sa.JSON()),
    ):
        op.add_column("paycheck_batches", sa.Column(name, typ))
    op.add_column(
        "paycheck_batches",
        sa.Column("prior_receipt_id", sa.String(64), sa.ForeignKey("paycheck_batches.id")),
    )
    op.create_unique_constraint(
        "uq_paycheck_revision",
        "paycheck_batches",
        [
            "plan_id",
            "batch_ref",
            "source_code",
            "revision",
        ],
    )
    for name, size in (("activity_ref", 256), ("source_code", 128), ("activity_kind", 32)):
        op.add_column("paycheck_lines", sa.Column(name, sa.String(size)))
    op.create_unique_constraint("uq_batch_activity", "paycheck_lines", ["batch_id", "activity_ref"])
    # Legacy rows do not prove provider acceptance, source, eligible payroll or closure.
    op.execute(
        "UPDATE paycheck_batches SET verdict='NEEDS_EVIDENCE', reason_code='LEGACY_UNATTRIBUTED'"
    )


def downgrade() -> None:
    op.drop_table("plan_comparisons")
    op.drop_table("plan_balance_values")
    op.drop_constraint("uq_batch_activity", "paycheck_lines", type_="unique")
    for name in ("activity_kind", "source_code", "activity_ref"):
        op.drop_column("paycheck_lines", name)
    op.drop_constraint("uq_paycheck_revision", "paycheck_batches", type_="unique")
    for name in (
        "prior_receipt_id",
        "observed_usd",
        "expected_usd",
        "reason_code",
        "election_ref",
        "input_digest",
        "evidence_ref",
        "evidence_kind",
        "source_code",
        "revision",
        "payroll_date",
    ):
        op.drop_column("paycheck_batches", name)
    op.drop_constraint("uq_plan_election_record", "plan_elections", type_="unique")
    # If history exists that the prior schema cannot express, fail instead of deleting evidence.
    op.create_unique_constraint(
        "uq_plan_election", "plan_elections", ["plan_id", "participant_type", "fund_id"]
    )
    for name in ("provider_accepted", "evidence_kind", "evidence_ref", "source_code"):
        op.drop_column("plan_elections", name)
