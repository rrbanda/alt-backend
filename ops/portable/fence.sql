-- AR-004: install by the ledger DBA after approved migration; no rows on
-- install. Only the independent retirement operator can append receipts.
CREATE SCHEMA portable_fence;
REVOKE ALL ON SCHEMA portable_fence FROM PUBLIC;
CREATE TABLE portable_fence.evidence(
 ref text PRIMARY KEY CHECK(ref ~ '^[0-9a-f]{64}$'), body jsonb NOT NULL
);
CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON portable_fence.evidence
FOR EACH ROW EXECUTE FUNCTION public.reject_replay_change();
CREATE TABLE portable_fence.receipt(
 seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 account text NOT NULL, ref text NOT NULL UNIQUE CHECK(ref ~ '^[0-9a-f]{64}$'),
 body jsonb NOT NULL, recorded timestamptz NOT NULL DEFAULT clock_timestamp(),
 CHECK ((body->>'account'=account AND body->>'mode'='PAPER') IS TRUE)
);
CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON portable_fence.receipt
FOR EACH ROW EXECUTE FUNCTION public.reject_replay_change();
GRANT USAGE ON SCHEMA portable_fence TO alt_paper_executor;
GRANT SELECT ON portable_fence.receipt,portable_fence.evidence TO alt_paper_executor;
CREATE FUNCTION portable_fence.serialize() RETURNS trigger LANGUAGE plpgsql
SET search_path=pg_catalog AS $$
BEGIN
 IF current_user <> session_user OR NEW.body->>'scope' IS DISTINCT FROM 'paper:local-strategy-shadow'
 THEN RAISE EXCEPTION 'Expected trusted operator and Paper scope'; END IF;
 PERFORM pg_advisory_xact_lock(hashtextextended('pv-submit:'||(NEW.body->>'scope'),0));
 RETURN NEW;
END $$;
CREATE TRIGGER serialize BEFORE INSERT ON portable_fence.receipt
FOR EACH ROW EXECUTE FUNCTION portable_fence.serialize();
-- No application principal may issue a fence receipt. Record from the
-- trusted DBA/control plane only after retirement evidence has been checked.
