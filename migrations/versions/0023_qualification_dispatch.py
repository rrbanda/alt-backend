"""AR-002/006: freeze qualification evidence and revoke pending permits on correction."""

import sqlalchemy as sa
from alembic import op

revision = "0023"
down_revision = "0022"


def upgrade():
    op.add_column("tickets", sa.Column("qualification_digest", sa.String(64)))
    op.add_column(
        "entry_releases",
        sa.Column("qualification_trial_id", sa.String(64), sa.ForeignKey("research_trials.id")),
    )
    op.create_index(
        "ix_entry_releases_qualification_trial_id", "entry_releases", ["qualification_trial_id"]
    )
    # Pre-existing SEC releases predate the qualification pin. Never reconstruct
    # a historical approval from today's strategy status. Existing stops survive.
    op.execute("""UPDATE entry_releases e SET revoked=true FROM tickets t WHERE t.id=e.ticket_id AND
        NOT e.revoked AND t.strategy_version IN
            ('STRAT-002-SEC-EPS-YOY.reference-v1','STRAT-002-SEC-EPS-YOY.basic-iex-v1')""")
    op.execute("""CREATE FUNCTION revoke_trial_dispatch() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN UPDATE entry_releases SET revoked=true
        WHERE qualification_trial_id=OLD.id AND NOT revoked;
        RETURN NEW; END $$""")
    op.execute("""CREATE TRIGGER revoke_trial_dispatch AFTER UPDATE ON research_trials
        FOR EACH ROW WHEN (to_jsonb(OLD) IS DISTINCT FROM to_jsonb(NEW))
        EXECUTE FUNCTION revoke_trial_dispatch()""")


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS
        (SELECT 1 FROM tickets WHERE qualification_digest IS NOT NULL)
        THEN RAISE EXCEPTION 'Cannot discard qualified ticket evidence'; END IF; END $$""")
    op.execute("DROP TRIGGER revoke_trial_dispatch ON research_trials")
    op.execute("DROP FUNCTION revoke_trial_dispatch()")
    op.drop_column("entry_releases", "qualification_trial_id")
    op.drop_column("tickets", "qualification_digest")
