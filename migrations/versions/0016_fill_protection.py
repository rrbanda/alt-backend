"""AR-003: recoverable GTC protective stops per confirmed entry execution."""

import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"


def upgrade():
    op.add_column("tickets", sa.Column("protection_policy", sa.String(32)))
    op.create_table(
        "managed_entries",
        sa.Column("leg_id", sa.String(64), sa.ForeignKey("ticket_legs.id"), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("terms", sa.JSON(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("observation", sa.JSON()),
    )
    op.create_index("ix_managed_entries_scope", "managed_entries", ["scope"])
    op.create_table(
        "protection_lots",
        sa.Column("id", sa.String(48), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("account_id", sa.String(64), sa.ForeignKey("accounts.id"), nullable=False),
        sa.Column("leg_id", sa.String(64), sa.ForeignKey("ticket_legs.id"), nullable=False),
        sa.Column("execution_id", sa.String(256), nullable=False),
        sa.Column("terms", sa.JSON(), nullable=False),
        sa.Column("qty", sa.Numeric(38, 18), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("native_id", sa.String(64)),
        sa.Column("observed", sa.JSON()),
        sa.UniqueConstraint("scope", "account_id", "execution_id", name="uq_stop_execution"),
        sa.CheckConstraint(
            "qty>0 AND state IN ('PENDING','UNKNOWN','WORKING','PARTIAL','FILLED','INACTIVE')"
        ),
    )
    op.create_index("ix_protection_lots_leg_id", "protection_lots", ["leg_id"])
    op.execute("""CREATE FUNCTION protect_stop_terms() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN IF TG_OP='DELETE' THEN RAISE EXCEPTION 'protection history retained'; END IF;
        IF (to_jsonb(OLD)-ARRAY['state','native_id','observed','observation']) IS DISTINCT FROM
           (to_jsonb(NEW)-ARRAY['state','native_id','observed','observation']) OR
           (OLD.state!='PENDING' AND NEW.state='PENDING') THEN RAISE EXCEPTION 'stop terms frozen'; END IF;
        RETURN NEW; END; $$""")
    op.execute("""CREATE TRIGGER immutable_stop_terms BEFORE UPDATE OR DELETE ON protection_lots
                  FOR EACH ROW EXECUTE FUNCTION protect_stop_terms()""")
    op.execute("""CREATE TRIGGER immutable_managed_entry BEFORE UPDATE OR DELETE ON managed_entries
                  FOR EACH ROW EXECUTE FUNCTION protect_stop_terms()""")


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS (SELECT 1 FROM managed_entries) OR EXISTS (SELECT 1 FROM protection_lots) THEN
        RAISE EXCEPTION 'Cannot discard protection history'; END IF; END $$""")
    op.drop_table("protection_lots")
    op.drop_table("managed_entries")
    op.drop_column("tickets", "protection_policy")
    op.execute("DROP FUNCTION protect_stop_terms()")
