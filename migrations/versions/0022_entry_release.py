"""AR-002/BT1: freeze quote policy and fence managed dispatch on issuer revocation."""

from alembic import op
import sqlalchemy as sa

revision = "0022"
down_revision = "0021"


def upgrade():
    op.add_column("tickets", sa.Column("conformance_fee_usd", sa.Numeric(38, 18)))
    op.add_column("tickets", sa.Column("quote_policy", sa.String(32)))
    op.create_table(
        "entry_releases",
        sa.Column("ticket_id", sa.String(64), sa.ForeignKey("tickets.id"), primary_key=True),
        sa.Column("manifest_digest", sa.String(64), nullable=False),
        sa.Column("signal_id", sa.String(64), sa.ForeignKey("signals.id"), nullable=False),
        sa.Column("scan_id", sa.String(64), sa.ForeignKey("scan_runs.id"), nullable=False),
        sa.Column("strategy_id", sa.String(64), sa.ForeignKey("strategies.id"), nullable=False),
        sa.Column("revoked", sa.Boolean(), nullable=False),
    )
    op.execute("""CREATE FUNCTION retain_entry_release() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN IF TG_OP='DELETE' OR OLD.revoked OR NOT NEW.revoked OR
        (to_jsonb(OLD)-'revoked') IS DISTINCT FROM (to_jsonb(NEW)-'revoked') THEN
        RAISE EXCEPTION 'Entry release is immutable except for revocation'; END IF;
        RETURN NEW; END $$""")
    op.execute("""CREATE TRIGGER retain_entry_release BEFORE UPDATE OR DELETE ON entry_releases
               FOR EACH ROW EXECUTE FUNCTION retain_entry_release()""")
    for table, column in (
        ("signals", "signal_id"),
        ("scan_runs", "scan_id"),
        ("strategies", "strategy_id"),
    ):
        op.create_index("ix_entry_releases_" + column, "entry_releases", [column])
        op.execute(f"""CREATE FUNCTION invalidate_{column}_release() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN UPDATE entry_releases SET revoked=true WHERE {column}=OLD.id AND NOT revoked;
            RETURN NEW; END $$""")
        op.execute(f"""CREATE TRIGGER invalidate_entry_release AFTER UPDATE ON {table}
            FOR EACH ROW WHEN (OLD IS DISTINCT FROM NEW) EXECUTE FUNCTION invalidate_{column}_release()""")


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS(SELECT 1 FROM entry_releases) OR EXISTS(
        SELECT 1 FROM tickets WHERE quote_policy IS NOT NULL) THEN
        RAISE EXCEPTION 'Cannot discard issued execution terms'; END IF; END $$""")
    for table, column in (
        ("signals", "signal_id"),
        ("scan_runs", "scan_id"),
        ("strategies", "strategy_id"),
    ):
        op.execute(f"DROP TRIGGER invalidate_entry_release ON {table}")
        op.execute(f"DROP FUNCTION invalidate_{column}_release()")
    op.drop_table("entry_releases")
    op.execute("DROP FUNCTION retain_entry_release()")
    op.drop_column("tickets", "quote_policy")
    op.drop_column("tickets", "conformance_fee_usd")
