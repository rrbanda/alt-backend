"""AR-002/003: one stable OCO attempt, immutable terms, mutable observations."""

import sqlalchemy as sa
from alembic import op

revision = "0037"
down_revision = "0036"


def upgrade():
    op.create_table(
        "momentum_simulation_sessions",
        sa.Column("scope", sa.String(256), primary_key=True),
        sa.Column("study", sa.String(64), primary_key=True),
        sa.Column("session", sa.Date, primary_key=True),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("receipt", sa.JSON, nullable=False),
    )
    op.execute(
        "CREATE TRIGGER retain_momentum_session BEFORE UPDATE OR DELETE ON momentum_simulation_sessions FOR EACH ROW EXECUTE FUNCTION reject_replay_change()"
    )
    op.create_table(
        "momentum_oco_attempts",
        sa.Column("id", sa.String(48), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("account_id", sa.String(64), sa.ForeignKey("accounts.id"), nullable=False),
        sa.Column("parent_id", sa.String(64), nullable=False),
        sa.Column("terms", sa.JSON, nullable=False),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("observation", sa.JSON),
    )
    for col in ("scope", "parent_id"):
        op.create_index("ix_momentum_oco_attempts_" + col, "momentum_oco_attempts", [col])
    op.execute("""CREATE FUNCTION retain_momentum_oco() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN IF TG_OP='DELETE' OR (to_jsonb(OLD)-'observation'-'state') IS DISTINCT FROM
      (to_jsonb(NEW)-'observation'-'state') THEN RAISE EXCEPTION 'Immutable OCO claim'; END IF; RETURN NEW; END $$""")
    op.execute(
        "CREATE TRIGGER retain_momentum_oco BEFORE UPDATE OR DELETE ON momentum_oco_attempts FOR EACH ROW EXECUTE FUNCTION retain_momentum_oco()"
    )


def downgrade():
    op.execute(
        "DO $$ BEGIN IF EXISTS(SELECT 1 FROM momentum_simulation_sessions) THEN RAISE EXCEPTION 'Preserve momentum session ledger'; END IF; END $$"
    )
    op.drop_table("momentum_simulation_sessions")
    op.execute(
        "DO $$ BEGIN IF EXISTS(SELECT 1 FROM momentum_oco_attempts) THEN RAISE EXCEPTION 'Preserve momentum OCO evidence'; END IF; END $$"
    )
    op.drop_table("momentum_oco_attempts")
    op.execute("DROP FUNCTION retain_momentum_oco()")
