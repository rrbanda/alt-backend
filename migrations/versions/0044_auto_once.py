"""One immutable owner enablement; no trading gate or automation enabled by migration."""

from alembic import op

revision = "0044"
down_revision = "0043"


def upgrade():
    op.execute("LOCK TABLE trading_gates IN SHARE ROW EXCLUSIVE MODE")
    op.execute("""CREATE TABLE paper_auto_once (
        gate_id integer PRIMARY KEY CHECK(gate_id=1),
        generation bigint NOT NULL CHECK(generation=0),
        scope text NOT NULL, desk varchar(64) NOT NULL REFERENCES accounts(id),
        native text NOT NULL UNIQUE, activation text UNIQUE NOT NULL,
        ticket text UNIQUE NOT NULL REFERENCES paper_validation_tickets(id),
        owner_subject text NOT NULL, policy jsonb NOT NULL)""")
    op.execute("""CREATE TRIGGER immutable_auto_once BEFORE UPDATE OR DELETE ON paper_auto_once
      FOR EACH ROW EXECUTE FUNCTION reject_replay_change()""")
    # 0043 tracks every gate write since deployment. Bootstrap *only* the
    # originally observed row; absence thereafter must never be treated as zero.
    op.execute("""INSERT INTO paper_validation_epochs(scope,generation)
        SELECT environment||':'||installation_id,0 FROM trading_gates
        WHERE id=1 AND environment='paper' AND installation_id='local-strategy-shadow'
        AND gate_status='FROZEN' AND updated_at='2026-11-21T03:03:05.821536Z'
        ON CONFLICT DO NOTHING""")
    op.execute("""CREATE FUNCTION retain_stop_epoch() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF TG_OP='DELETE' THEN RAISE EXCEPTION 'Preserve stop epoch'; END IF;
          IF NEW.scope<>OLD.scope OR NEW.generation<>OLD.generation+1 THEN
              RAISE EXCEPTION 'Nonmonotonic stop epoch'; END IF;
          RETURN NEW;
        END $$""")
    op.execute("""CREATE TRIGGER retain_stop_epoch BEFORE UPDATE OR DELETE
        ON paper_validation_epochs
        FOR EACH ROW EXECUTE FUNCTION retain_stop_epoch()""")


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS(SELECT 1 FROM paper_auto_once) THEN
        RAISE EXCEPTION 'Preserve one-shot authorization'; END IF; END $$""")
    op.execute("DROP TRIGGER retain_stop_epoch ON paper_validation_epochs")
    op.execute("DROP FUNCTION retain_stop_epoch()")
    op.execute("DROP TABLE paper_auto_once")
