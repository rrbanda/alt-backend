"""AR-001/007: durable account strategy and uniquely claimed exchange sessions."""

import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"


def upgrade():
    op.create_table(
        "strategy_activations",
        sa.Column("id", sa.String(64), primary_key=True),
        *[
            sa.Column(k, sa.String(n), nullable=False)
            for k, n in [("scope", 256), ("actor", 256), ("mode", 8), ("version", 128)]
        ],
        sa.Column("account_id", sa.String(64), sa.ForeignKey("accounts.id"), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("requested_limits", sa.JSON()),
        sa.Column("signed_grant", sa.JSON()),
        sa.Column("next_check", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("scope", "actor", "mode", "account_id", name="uq_activation_account"),
    )
    op.create_index("ix_strategy_activations_next_check", "strategy_activations", ["next_check"])
    op.create_table(
        "activation_runs",
        sa.Column("version",sa.String(128),nullable=False),
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column(
            "activation_id", sa.String(64), sa.ForeignKey("strategy_activations.id"), nullable=False
        ),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("session", sa.Date(), nullable=False),
        sa.Column("observed", sa.DateTime(timezone=True), nullable=False),
        sa.Column("scan_id", sa.String(64), sa.ForeignKey("desk_scans.id")),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.UniqueConstraint("activation_id", "revision", "session", name="uq_activation_slot"),
    )
    op.create_index("ix_activation_runs_activation_id", "activation_runs", ["activation_id"])


def downgrade():
    op.drop_table("activation_runs")
    op.drop_table("strategy_activations")
