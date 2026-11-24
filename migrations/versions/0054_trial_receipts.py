"""One claimed reconciliation per phase. No receipts or grants installed."""

from alembic import op

revision = "0054_trial_receipts"
down_revision = "0053_trial_history"


def upgrade():
    op.execute("""CREATE TABLE mechanical_check_claims (
        original text NOT NULL REFERENCES standing_probes(ticket),
        phase text NOT NULL CHECK(phase IN ('CLOSE','PREFLIGHT')),
        successor text REFERENCES mechanical_pairs_v2(successor),
        started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY(original,phase),
        CHECK((phase='CLOSE')=(successor IS NULL)))""")
    op.execute("""CREATE TABLE mechanical_check_results (
        original text NOT NULL, phase text NOT NULL, ref text NOT NULL UNIQUE,
        body jsonb NOT NULL, previous text REFERENCES mechanical_check_results(ref),
        recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(), writer name NOT NULL,
        PRIMARY KEY(original,phase),
        FOREIGN KEY(original,phase) REFERENCES mechanical_check_claims(original,phase),
        CHECK((phase='CLOSE')=(previous IS NULL)),
        CHECK(body ?& ARRAY['original','phase','outcome','previous']
            AND body->>'original'=original AND body->>'phase'=phase
            AND (body->>'previous') IS NOT DISTINCT FROM previous
            AND body->>'outcome' IN ('CONSISTENT','BLOCKED')))""")
    op.execute("""CREATE FUNCTION mechanical_check_writer() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN NEW.writer:=session_user; RETURN NEW; END $$""")
    op.execute("""CREATE TRIGGER bind_receipt_writer BEFORE INSERT ON mechanical_check_results
        FOR EACH ROW EXECUTE FUNCTION mechanical_check_writer()""")
    for table in ("mechanical_check_claims", "mechanical_check_results"):
        op.execute(f"REVOKE ALL ON {table} FROM PUBLIC")
        op.execute(f"""CREATE TRIGGER preserve_check BEFORE UPDATE OR DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION reject_replay_change()""")


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS(SELECT 1 FROM mechanical_check_claims) THEN
        RAISE EXCEPTION 'Preserve trial reconciliation history'; END IF; END $$""")
    op.execute("DROP TABLE mechanical_check_results,mechanical_check_claims")
    op.execute("DROP FUNCTION mechanical_check_writer()")
