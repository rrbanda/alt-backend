"""Evidence only: no legacy rows copied, new authority, roles or privileges."""

from alembic import op

revision = "0053_trial_history"
down_revision = "0052_entry_diagnostics"


def upgrade():
    op.execute("""CREATE TABLE mechanical_pairs_v2 (
        native text PRIMARY KEY REFERENCES standing_sleeves(native),
        original text UNIQUE NOT NULL REFERENCES standing_probes(ticket),
        original_client text UNIQUE NOT NULL,
        pinned_disposition text NOT NULL CHECK(pinned_disposition='UNKNOWN_IN_FLIGHT'),
        successor text UNIQUE NOT NULL CHECK(successor ~ '^[0-9a-f]{64}$' AND successor<>original),
        successor_client text UNIQUE NOT NULL,
        proposal jsonb NOT NULL,
        CHECK(original_client='pv-'||left(original,40)),
        CHECK(successor_client='pv2-'||left(successor,40)))""")
    op.execute("""CREATE FUNCTION mechanical_pair_binding() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NOT EXISTS (SELECT 1 FROM standing_probes p
            JOIN paper_validation_handoff_status h ON h.id=p.ticket
            JOIN paper_validation_gates g USING(scope,desk)
            JOIN standing_grants a ON a.id=p.grant_id
            JOIN paper_validation_tickets t ON t.id=p.ticket
            WHERE p.native=NEW.native AND g.native=p.native AND a.native=p.native
            AND a.term='DATED_MECHANICAL_PREFLIGHT_V1'
            AND (a.scope,a.desk,a.id)=(t.scope,t.desk,t.activation)
            AND t.terms->>'native'=a.native AND t.terms->>'activation'=a.id
            AND t.terms->'order'->>'symbol'='AAPL' AND t.terms->'order'->>'kind'='MECHANICAL'
            AND NEW.proposal @> jsonb_build_object('original',t.id,'scope',a.scope,
                'desk',a.desk,'native',a.native)
            AND h.id=NEW.original AND h.client_id=NEW.original_client
            AND h.handoff_status=NEW.pinned_disposition)
          THEN RAISE EXCEPTION 'Pinned dated UNKNOWN required'; END IF;
          RETURN NEW;
        END $$""")
    op.execute("""CREATE TRIGGER bind_original BEFORE INSERT ON mechanical_pairs_v2
        FOR EACH ROW EXECUTE FUNCTION mechanical_pair_binding()""")
    op.execute("""CREATE TABLE mechanical_observations_v2 (
        seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        native text NOT NULL REFERENCES mechanical_pairs_v2(native),
        observed_at timestamptz NOT NULL, receipt jsonb NOT NULL,
        blocked boolean NOT NULL, recorded_at timestamptz NOT NULL DEFAULT clock_timestamp())""")
    op.execute("CREATE INDEX mechanical_replay_v2 ON mechanical_observations_v2(native,seq)")
    for table in ("mechanical_pairs_v2", "mechanical_observations_v2"):
        op.execute(f"REVOKE ALL ON {table} FROM PUBLIC")
        op.execute(
            f"CREATE TRIGGER retain_rows BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION reject_replay_change()"
        )


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS(SELECT 1 FROM mechanical_pairs_v2) THEN
        RAISE EXCEPTION 'Preserve mechanical history'; END IF; END $$""")
    op.execute("DROP TABLE mechanical_observations_v2, mechanical_pairs_v2")
    op.execute("DROP FUNCTION mechanical_pair_binding()")
