"""Private successor consent and one-shot action journal. No enrollment or dispatch."""

from alembic import op

revision = "0055_trial_claims"
down_revision = "0054_trial_receipts"


def upgrade():
    op.execute("""CREATE TABLE mechanical_authority_v2 (
        successor text PRIMARY KEY REFERENCES mechanical_pairs_v2(successor),
        ref text UNIQUE NOT NULL,
        terms jsonb NOT NULL, close_ref text NOT NULL REFERENCES mechanical_check_results(ref),
        issued timestamptz NOT NULL DEFAULT clock_timestamp(), issuer name NOT NULL,
        CHECK(terms ?& ARRAY['successor','closeReceipt','entryFrom','entryUntil']),
        CHECK(terms->>'successor'=successor AND terms->>'closeReceipt'=close_ref))""")
    op.execute("""CREATE FUNCTION mechanical_authority_origin() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN NEW.issuer:=session_user;
          IF NOT EXISTS (SELECT 1 FROM mechanical_pairs_v2 v JOIN mechanical_check_results r
              ON v.original=r.original WHERE v.successor=NEW.successor AND r.ref=NEW.close_ref
              AND r.phase='CLOSE' AND r.body->>'outcome'='CONSISTENT'
              AND r.recorded_at<=NEW.issued AND NEW.issued <
              (NEW.terms->>'entryFrom')::timestamptz-interval '5 minutes')
          THEN RAISE EXCEPTION 'Verified close and prospective consent required'; END IF;
          RETURN NEW; END $$""")
    op.execute("""CREATE TRIGGER bind_authority BEFORE INSERT ON mechanical_authority_v2
        FOR EACH ROW EXECUTE FUNCTION mechanical_authority_origin()""")
    op.execute("""CREATE TABLE mechanical_revocations_v2 (
        successor text PRIMARY KEY REFERENCES mechanical_authority_v2(successor),
        stopped_at timestamptz NOT NULL DEFAULT clock_timestamp())""")
    op.execute("""CREATE TABLE mechanical_claims_v2 (
        successor text NOT NULL REFERENCES mechanical_authority_v2(successor),
        kind text NOT NULL CHECK(kind IN ('ENTRY','CANCEL_PAIR','IOC','RECOVERY_OCO')),
        client text NOT NULL UNIQUE, command jsonb NOT NULL,
        preflight text NOT NULL REFERENCES mechanical_check_results(ref),
        claimed_at timestamptz NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY(successor,kind),
        CHECK(command ?& ARRAY['kind','client'] AND command->>'kind'=kind
              AND command->>'client'=client))""")
    op.execute("""CREATE FUNCTION mechanical_claim_binding() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE v mechanical_pairs_v2; a mechanical_authority_v2; predecessor text;
        BEGIN
          SELECT * INTO STRICT v FROM mechanical_pairs_v2 WHERE successor=NEW.successor;
          SELECT * INTO STRICT a FROM mechanical_authority_v2 WHERE successor=NEW.successor;
          IF NOT EXISTS(SELECT 1 FROM mechanical_check_results r WHERE r.ref=NEW.preflight
              AND r.original=v.original AND r.phase='PREFLIGHT' AND r.previous=a.close_ref
              AND r.body->>'outcome'='CONSISTENT' AND r.recorded_at<=NEW.claimed_at
              AND r.body->'context'->>'successor'=v.successor)
          THEN RAISE EXCEPTION 'Successor preflight not bound'; END IF;
          IF NEW.kind='ENTRY' THEN
            IF NEW.client<>v.successor_client OR NEW.command<>jsonb_build_object(
                'kind','ENTRY','ticket',v.successor,'client',v.successor_client,
                'grant',a.ref,'preflight',NEW.preflight)
              OR NEW.claimed_at<(a.terms->>'entryFrom')::timestamptz
              OR NEW.claimed_at>=(a.terms->>'entryUntil')::timestamptz
              OR EXISTS(SELECT 1 FROM mechanical_revocations_v2 WHERE successor=v.successor)
            THEN RAISE EXCEPTION 'Invalid successor entry claim'; END IF;
          ELSE
            predecessor:=CASE NEW.kind WHEN 'CANCEL_PAIR' THEN 'ENTRY'
                WHEN 'IOC' THEN 'CANCEL_PAIR' ELSE 'IOC' END;
            IF NOT EXISTS (SELECT 1 FROM mechanical_claims_v2 c WHERE c.successor=v.successor
                AND c.kind=predecessor AND c.preflight=NEW.preflight
                AND c.claimed_at<=NEW.claimed_at)
            THEN RAISE EXCEPTION 'Missing predecessor claim'; END IF;
          END IF;
          RETURN NEW; END $$""")
    op.execute("""CREATE TRIGGER bind_trial_claim BEFORE INSERT ON mechanical_claims_v2
        FOR EACH ROW EXECUTE FUNCTION mechanical_claim_binding()""")
    for table in ("mechanical_authority_v2", "mechanical_claims_v2", "mechanical_revocations_v2"):
        op.execute(f"REVOKE ALL ON {table} FROM PUBLIC")
        op.execute(f"""CREATE TRIGGER preserve_history BEFORE UPDATE OR DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION reject_replay_change()""")


def downgrade():
    op.execute("""DO $$ BEGIN IF EXISTS(SELECT 1 FROM mechanical_authority_v2) THEN
        RAISE EXCEPTION 'Preserve successor history'; END IF; END $$""")
    op.execute("DROP TABLE mechanical_claims_v2,mechanical_revocations_v2,mechanical_authority_v2")
    op.execute("DROP FUNCTION mechanical_claim_binding()")
    op.execute("DROP FUNCTION mechanical_authority_origin()")
