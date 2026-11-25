"""AR-004: dated Nov 24 Paper trial; no grant or readiness receipt on install."""

from importlib import import_module

from alembic import op

revision = "0050_dated_trial"
down_revision = "0048"
old = import_module("migrations.versions.0047_local_admin")
NEW = """ OR (term='DATED_MECHANICAL_PREFLIGHT_V1' AND expires IS NOT NULL
 AND expires=timestamptz '2026-11-24 14:31:00+00' AND issued<timestamptz '2026-11-24 14:25:00+00'
 AND scope='paper:local-strategy-shadow' AND policy @> '{"advancePolicy":"DATED_MECHANICAL_PREFLIGHT_V1","session":"2026-11-24","strategyEnabled": false,"procedureScope":"mechanical","mode":"PAPER","entryTiming":"ALT_MOM_PAPER_RTH_0930_V1","issuerChannel":"LOCAL_PODMAN_ADMIN","brokerEndpoint":"https://paper-api.alpaca.markets"}'::jsonb)"""


def upgrade():
    old.constraint(old.BASE + old.ADMIN + NEW)
    op.execute(
        "CREATE UNIQUE INDEX dated_one_approval ON standing_grants(native) WHERE term='DATED_MECHANICAL_PREFLIGHT_V1'"
    )
    op.execute("""CREATE TABLE dated_trial_checks(grant_id text NOT NULL REFERENCES standing_grants(id),phase text NOT NULL,
        outcome text NOT NULL,boot text NOT NULL,stream_generation bigint NOT NULL,observed_at timestamptz NOT NULL,
        receipt jsonb NOT NULL,PRIMARY KEY(grant_id,phase), CHECK((phase='CLAIM' and outcome='STARTED') OR
        (phase='RESULT' and outcome in ('GO','NO_GO'))))""")
    op.execute(
        "CREATE TRIGGER immutable_dated_check BEFORE UPDATE OR DELETE ON dated_trial_checks FOR EACH ROW EXECUTE FUNCTION reject_replay_change()"
    )


def downgrade():
    old.constraint(old.BASE + old.ADMIN)
    op.execute("DROP TABLE dated_trial_checks")
    op.execute("DROP INDEX dated_one_approval")
