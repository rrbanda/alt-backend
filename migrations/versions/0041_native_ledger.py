"""AR-004: dedicated first-party Paper equity history; no legacy backfill."""

import sqlalchemy as sa
from alembic import op

revision = "0041"
down_revision = "0040"


def upgrade():
    op.create_table(
        "momentum_native_openings",
        sa.Column("native", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), unique=True, nullable=False),
        sa.Column("desk", sa.String(64), sa.ForeignKey("accounts.id"), unique=True, nullable=False),
        sa.Column("body", sa.JSON, nullable=False),
    )
    op.create_table(
        "momentum_native_minutes",
        sa.Column(
            "native",
            sa.String(64),
            sa.ForeignKey("momentum_native_openings.native"),
            primary_key=True,
        ),
        sa.Column("minute", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("body", sa.JSON, nullable=False),
    )
    for t in ("momentum_native_openings", "momentum_native_minutes"):
        op.execute(
            f"CREATE TRIGGER retain_{t} BEFORE UPDATE OR DELETE ON {t} FOR EACH ROW EXECUTE FUNCTION reject_replay_change()"
        )


def downgrade():
    op.execute(
        "DO $$ BEGIN IF EXISTS(SELECT 1 FROM momentum_native_openings) THEN RAISE EXCEPTION 'Preserve native baseline'; END IF; END $$"
    )
    op.drop_table("momentum_native_minutes")
    op.drop_table("momentum_native_openings")
