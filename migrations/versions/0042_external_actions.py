"""AR-002/004: exact external-position authorizations, attempts and evidence."""

import sqlalchemy as sa
from alembic import op

revision = "0042"
down_revision = "0041"


def upgrade():
    op.create_table(
        "external_actions",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("desk", sa.String(64), sa.ForeignKey("accounts.id"), nullable=False),
        sa.Column("nonce", sa.String(36), nullable=False),
        sa.Column("terms", sa.JSON, nullable=False),
        sa.Column("signature", sa.String(128), nullable=False),
        sa.UniqueConstraint("scope", "desk", "nonce"),
    )
    op.create_table(
        "external_action_slots",
        sa.Column("native", sa.String(36), primary_key=True),
        sa.Column("asset", sa.String(36), primary_key=True),
        sa.Column(
            "action",
            sa.String(64),
            sa.ForeignKey("external_actions.id"),
            unique=True,
            nullable=False,
        ),
    )
    op.create_table(
        "external_action_attempts",
        sa.Column("action", sa.String(64), sa.ForeignKey("external_actions.id"), primary_key=True),
    )
    op.create_table(
        "external_action_events",
        sa.Column("seq", sa.BigInteger, primary_key=True),
        sa.Column(
            "action",
            sa.String(64),
            sa.ForeignKey("external_actions.id"),
            nullable=False,
            index=True,
        ),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("body", sa.JSON, nullable=False),
    )
    for table in ("external_actions", "external_action_attempts", "external_action_events"):
        op.execute(
            f"CREATE TRIGGER retain_{table} BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION reject_replay_change()"
        )


def downgrade():
    op.execute(
        "DO $$ BEGIN IF EXISTS(SELECT 1 FROM external_actions) THEN RAISE EXCEPTION "
        "'Preserve external action history'; END IF; END $$"
    )
    for table in (
        "external_action_events",
        "external_action_attempts",
        "external_action_slots",
        "external_actions",
    ):
        op.drop_table(table)
