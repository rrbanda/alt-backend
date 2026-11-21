"""AR-002/004: prospective seven-day grants; no implicit enrollment or carryover."""

from alembic import op

revision = "0045"
down_revision = "0044"


def upgrade():
    op.execute("""CREATE TABLE standing_sleeves(
        scope text NOT NULL,desk varchar(64) NOT NULL REFERENCES accounts(id),
        native text NOT NULL UNIQUE,baseline jsonb NOT NULL,PRIMARY KEY(scope,desk,native))""")
    op.execute("""CREATE TABLE standing_grants(
        id text PRIMARY KEY,scope text NOT NULL,desk varchar(64) NOT NULL,native text NOT NULL,
        generation bigint NOT NULL CHECK(generation=0),issued timestamptz NOT NULL,
        expires timestamptz NOT NULL,policy jsonb NOT NULL,disabled_at timestamptz,
        FOREIGN KEY(scope,desk,native) REFERENCES standing_sleeves(scope,desk,native),
        CHECK(expires-issued=interval '168 hours'),UNIQUE(scope,desk,native,issued))""")
    op.execute("""CREATE TABLE standing_probes(
        native text PRIMARY KEY REFERENCES standing_sleeves(native),grant_id text NOT NULL
        REFERENCES standing_grants(id),ticket text NOT NULL UNIQUE REFERENCES paper_validation_tickets(id))""")
    op.execute("""CREATE TABLE standing_probe_samples(
        seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        ticket text NOT NULL REFERENCES standing_probes(ticket),
        at timestamptz NOT NULL DEFAULT clock_timestamp(), body jsonb NOT NULL)""")
    op.execute("CREATE INDEX standing_probe_history ON standing_probe_samples(ticket,seq)")
    for t in ("standing_sleeves", "standing_probes", "standing_probe_samples"):
        op.execute(
            f"CREATE TRIGGER preserve_{t} BEFORE UPDATE OR DELETE ON {t} "
            "FOR EACH ROW EXECUTE FUNCTION reject_replay_change()"
        )
    op.execute("""CREATE FUNCTION standing_grant_edit() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF TG_OP='DELETE' THEN RAISE EXCEPTION 'Immutable authority history'; END IF;
          IF (to_jsonb(NEW)-'disabled_at')<>(to_jsonb(OLD)-'disabled_at')
            OR OLD.disabled_at IS NOT NULL OR NEW.disabled_at IS NULL THEN
            RAISE EXCEPTION 'Grant cannot be edited or rearmed'; END IF;
          RETURN NEW;
        END $$""")
    op.execute("""CREATE TRIGGER guard_standing_grant BEFORE UPDATE OR DELETE ON standing_grants
        FOR EACH ROW EXECUTE FUNCTION standing_grant_edit()""")


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS(SELECT 1 FROM standing_sleeves)
        THEN RAISE EXCEPTION 'Preserve standing authority and sleeve evidence'; END IF; END $$""")
    op.execute("DROP TABLE standing_probe_samples,standing_probes,standing_grants,standing_sleeves")
    op.execute("DROP FUNCTION standing_grant_edit()")
