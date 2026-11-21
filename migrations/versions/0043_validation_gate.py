"""Separate account validation state; no backfill or activation of legacy gates."""

from alembic import op

revision = "0043"
down_revision = "0042"


def upgrade():
    op.execute("""CREATE TABLE paper_validation_epochs (
        scope text PRIMARY KEY, generation bigint NOT NULL DEFAULT 0)""")
    op.execute("""CREATE TABLE paper_validation_gates (
        scope text NOT NULL, desk varchar(64) NOT NULL REFERENCES accounts(id),
        native text NOT NULL UNIQUE, generation bigint NOT NULL, expires timestamptz NOT NULL,
        activation text NOT NULL, baseline jsonb NOT NULL, state text NOT NULL
        CHECK(state IN ('DISABLED','PAPER_TEST_READY','PAPER_TEST_RUNNING','PAPER_TEST_PAUSED')),
        PRIMARY KEY(scope,desk))""")
    op.execute("""CREATE TABLE paper_validation_tickets (
        id text PRIMARY KEY, scope text NOT NULL, desk varchar(64) NOT NULL,
        activation text NOT NULL, generation bigint NOT NULL CHECK(generation>=0),
        terms jsonb NOT NULL, expires timestamptz NOT NULL, revoked boolean NOT NULL DEFAULT false,
        client_id text UNIQUE,
        FOREIGN KEY(scope,desk) REFERENCES paper_validation_gates(scope,desk))""")
    op.execute("""CREATE TABLE paper_validation_stop_recovery(
        ticket text NOT NULL REFERENCES paper_validation_tickets(id),
        generation bigint NOT NULL, client_id text NOT NULL,
        PRIMARY KEY(ticket,generation))""")
    op.execute("""CREATE TABLE paper_validation_recovery_decisions(
        scope text NOT NULL, desk varchar(64) NOT NULL REFERENCES accounts(id),
        native text NOT NULL, generation bigint NOT NULL, packet jsonb NOT NULL,
        PRIMARY KEY(scope,desk,native,generation))""")
    op.execute("""CREATE TABLE paper_validation_order_reads(
        ticket text NOT NULL REFERENCES paper_validation_tickets(id),
        evidence text NOT NULL, body jsonb NOT NULL, PRIMARY KEY(ticket,evidence))""")
    for name in ("paper_validation_recovery_decisions", "paper_validation_order_reads"):
        op.execute(
            f"CREATE TRIGGER retain_rows BEFORE UPDATE OR DELETE ON {name} "
            "FOR EACH ROW EXECUTE FUNCTION reject_replay_change()"
        )
    op.execute("""CREATE VIEW paper_validation_handoff_status AS
        SELECT t.id,t.scope,t.desk,t.client_id,
        CASE WHEN t.client_id IS NULL THEN 'UNCLAIMED'
             WHEN EXISTS(SELECT 1 FROM paper_validation_order_reads r WHERE r.ticket=t.id)
             THEN 'BROKER_ORDER_IDENTIFIED' ELSE 'UNKNOWN_IN_FLIGHT' END AS handoff_status
        FROM paper_validation_tickets t""")
    op.execute("""CREATE FUNCTION invalidate_validation_gate() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE s text; epoch bigint;
        BEGIN
          IF TG_OP='UPDATE' AND (OLD.environment,OLD.installation_id) IS DISTINCT FROM
             (NEW.environment,NEW.installation_id) THEN
             RAISE EXCEPTION 'Immutable gate scope'; END IF;
          IF TG_OP='DELETE' THEN s:=OLD.environment||':'||OLD.installation_id;
          ELSE s:=NEW.environment||':'||NEW.installation_id; END IF;
          PERFORM pg_advisory_xact_lock(hashtextextended('pv-submit:'||s, 0));
          INSERT INTO paper_validation_epochs(scope,generation) VALUES(s,1)
             ON CONFLICT(scope) DO UPDATE SET generation=paper_validation_epochs.generation+1
             RETURNING generation INTO epoch;
          UPDATE paper_validation_gates SET state='PAPER_TEST_PAUSED' WHERE scope=s;
          INSERT INTO paper_validation_stop_recovery(ticket,generation,client_id)
             SELECT id,epoch,client_id FROM paper_validation_tickets
             WHERE scope=s AND client_id IS NOT NULL ON CONFLICT DO NOTHING;
          RETURN NULL;
        END $$""")
    op.execute("""CREATE TRIGGER validation_gate_interlock AFTER INSERT OR UPDATE OR DELETE
        ON trading_gates FOR EACH ROW EXECUTE FUNCTION invalidate_validation_gate()""")
    op.execute("""CREATE FUNCTION validation_ticket_guard() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF (to_jsonb(OLD)-'revoked'-'client_id') <> (to_jsonb(NEW)-'revoked'-'client_id')
            OR (OLD.revoked AND NOT NEW.revoked)
            OR (OLD.client_id IS NOT NULL AND OLD.client_id IS DISTINCT FROM NEW.client_id)
          THEN RAISE EXCEPTION 'Immutable validation ticket'; END IF;
          IF NEW.revoked AND NOT OLD.revoked THEN
            PERFORM pg_advisory_xact_lock(hashtextextended('pv-submit:'||OLD.scope,0));
          END IF;
          RETURN NEW;
        END $$""")
    op.execute("""CREATE TRIGGER validation_ticket_update BEFORE UPDATE ON paper_validation_tickets
        FOR EACH ROW EXECUTE FUNCTION validation_ticket_guard()""")


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS(SELECT 1 FROM paper_validation_gates)
        OR EXISTS(SELECT 1 FROM paper_validation_epochs)
        OR EXISTS(SELECT 1 FROM paper_validation_recovery_decisions) THEN
        RAISE EXCEPTION 'Preserve validation evidence'; END IF; END $$""")
    op.execute("DROP TRIGGER validation_gate_interlock ON trading_gates")
    op.execute("DROP FUNCTION invalidate_validation_gate()")
    op.execute("DROP TRIGGER validation_ticket_update ON paper_validation_tickets")
    op.execute("DROP FUNCTION validation_ticket_guard()")
    op.execute("DROP VIEW paper_validation_handoff_status")
    op.execute("DROP TABLE paper_validation_order_reads,paper_validation_recovery_decisions")
    op.execute("DROP TABLE paper_validation_stop_recovery")
    op.execute(
        "DROP TABLE paper_validation_tickets, paper_validation_gates, paper_validation_epochs"
    )
