-- AR-004: Idempotent portable DB initialization.
-- Run as postgres superuser AFTER alembic upgrade head, BEFORE starting any service.
-- Creates all application roles and applies privilege grants.
--
-- Usage:
--   psql -h <host> -U postgres -d observer -v executor_pass="<pw>" \
--        -v reader_pass="<pw>" -v control_pass="<pw>" -v scanner_pass="<pw>" \
--        -f init-db.sql

-- ── Application roles ────────────────────────────────────────────────────────
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='alt_paper_executor') THEN
    EXECUTE format('CREATE ROLE alt_paper_executor LOGIN NOINHERIT NOSUPERUSER '
      'NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD %L', :'executor_pass');
  ELSE
    EXECUTE format('ALTER ROLE alt_paper_executor PASSWORD %L', :'executor_pass');
  END IF;
END $$;

DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='alt_paper_reader') THEN
    EXECUTE format('CREATE ROLE alt_paper_reader LOGIN NOINHERIT NOSUPERUSER '
      'NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD %L', :'reader_pass');
  ELSE
    EXECUTE format('ALTER ROLE alt_paper_reader PASSWORD %L', :'reader_pass');
  END IF;
END $$;

DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='alt_paper_control') THEN
    EXECUTE format('CREATE ROLE alt_paper_control LOGIN NOINHERIT NOSUPERUSER '
      'NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD %L', :'control_pass');
  ELSE
    EXECUTE format('ALTER ROLE alt_paper_control PASSWORD %L', :'control_pass');
  END IF;
END $$;

DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='alt_paper_scanner') THEN
    EXECUTE format('CREATE ROLE alt_paper_scanner LOGIN NOINHERIT NOSUPERUSER '
      'NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD %L', :'scanner_pass');
  ELSE
    EXECUTE format('ALTER ROLE alt_paper_scanner PASSWORD %L', :'scanner_pass');
  END IF;
END $$;

-- ── Scanner grants (ops/portable/scanner.sql content) ───────────────────────
GRANT SELECT ON accounts,strategy_activations,activation_runs,desk_scans,activity_events
    TO alt_paper_scanner;
GRANT UPDATE(next_check,active) ON strategy_activations TO alt_paper_scanner;
GRANT INSERT, UPDATE(observed,result,scan_id) ON activation_runs TO alt_paper_scanner;
GRANT INSERT ON desk_scans,activity_events TO alt_paper_scanner;

-- ── Portable fence schema (ops/portable/fence.sql content) ──────────────────
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_namespace WHERE nspname='portable_fence') THEN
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
  END IF;
END $$;

GRANT USAGE ON SCHEMA portable_fence TO alt_paper_executor;
GRANT SELECT ON portable_fence.receipt,portable_fence.evidence TO alt_paper_executor;

-- ── Control + reader grants (scripts/standing_control_acl.sql) ──────────────
-- ALT-MOM-01 tables (momentum, standing, validation, pilot, ...) were dropped by
-- migration 0078_drop_alt_mom_tables; their grants were removed with them.
GRANT USAGE ON SCHEMA public TO alt_paper_control, alt_paper_reader;
GRANT SELECT ON public.accounts, public.trading_gates TO alt_paper_control, alt_paper_reader;
GRANT SELECT ON public.alerts, public.reservations TO alt_paper_control;
GRANT SELECT, INSERT ON public.mandates, public.audit_events, public.audit_chain_heads
    TO alt_paper_control;
GRANT UPDATE (latest_sequence,latest_hash,latest_event_id,updated_at) ON public.audit_chain_heads TO alt_paper_control;
GRANT UPDATE (executor_lock) ON public.accounts TO alt_paper_control;
GRANT INSERT, UPDATE (gate_status,updated_by) ON public.trading_gates TO alt_paper_control;
GRANT USAGE ON SEQUENCE public.audit_events_id_seq, public.audit_chain_heads_id_seq,
    public.trading_gates_id_seq TO alt_paper_control;

-- ── Executor grants (scripts/standing_executor_acl.sql) ─────────────────────
GRANT USAGE ON SCHEMA public TO alt_paper_executor;
GRANT SELECT ON public.accounts, public.trading_gates, public.mandates, public.reservations,
    public.strategy_activations, public.activation_runs, public.desk_scans,
    public.risk_snapshots TO alt_paper_executor;
GRANT UPDATE (executor_lock) ON public.accounts, public.trading_gates TO alt_paper_executor;
GRANT SELECT, INSERT ON public.alerts TO alt_paper_executor;
GRANT INSERT ON public.risk_snapshots TO alt_paper_executor;

-- ── Reader API grants ────────────────────────────────────────────────────────
GRANT SELECT ON public.mandates, public.desk_scans, public.activation_runs,
    public.strategy_activations, public.alerts TO alt_paper_reader;
