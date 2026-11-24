"""AR-002: private append-only diagnostics, separate from broker observations."""

from alembic import op

revision = "0052_entry_diagnostics"
down_revision = "0051_handoff_evidence"


def upgrade():
    op.execute("""CREATE TABLE paper_entry_diagnostics (
        ticket text NOT NULL REFERENCES paper_validation_tickets(id),
        attempt text NOT NULL, client_id text, stage text NOT NULL,
        outcome text NOT NULL CHECK(outcome IN ('BLOCKED_BEFORE_SUBMISSION',
            'SUBMISSION_OUTCOME_UNKNOWN','SUBMITTED_ACKNOWLEDGED','REJECTED')),
        http_status integer CHECK(http_status BETWEEN 100 AND 599),
        recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY(ticket,attempt,stage))""")
    op.execute("REVOKE ALL ON paper_entry_diagnostics FROM PUBLIC")
    op.execute("""CREATE TRIGGER retain_rows BEFORE UPDATE OR DELETE ON paper_entry_diagnostics
        FOR EACH ROW EXECUTE FUNCTION reject_replay_change()""")


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS(SELECT 1 FROM paper_entry_diagnostics)
        THEN RAISE EXCEPTION 'Preserve entry evidence'; END IF; END $$""")
    op.execute("DROP TABLE paper_entry_diagnostics")
