-- AR-004: Idempotent portable DB initialization.
-- Run as postgres superuser AFTER alembic upgrade head, BEFORE starting any service.
-- Creates all application roles and applies privilege grants.
-- observer.sql is excluded — it requires a commissioned risk epoch and must be
-- run separately after the account/epoch is provisioned.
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
GRANT USAGE ON SCHEMA public TO alt_paper_control, alt_paper_reader;
GRANT SELECT ON public.accounts, public.trading_gates, public.paper_validation_epochs,
    public.momentum_run_positions TO alt_paper_control, alt_paper_reader;
GRANT SELECT ON public.alerts, public.reservations, public.external_action_slots,
    public.paper_auto_once TO alt_paper_control;
GRANT SELECT, INSERT ON public.standing_sleeves, public.standing_grants, public.mandates,
    public.audit_events, public.audit_chain_heads TO alt_paper_control;
GRANT UPDATE (disabled_at) ON public.standing_grants TO alt_paper_control;
GRANT UPDATE (latest_sequence,latest_hash,latest_event_id,updated_at) ON public.audit_chain_heads TO alt_paper_control;
GRANT UPDATE (executor_lock) ON public.accounts TO alt_paper_control;
GRANT INSERT, UPDATE (gate_status,updated_by) ON public.trading_gates TO alt_paper_control;
GRANT INSERT, UPDATE (generation) ON public.paper_validation_epochs TO alt_paper_control;
GRANT SELECT ON public.paper_validation_gates, public.paper_validation_tickets TO alt_paper_control;
GRANT UPDATE (state) ON public.paper_validation_gates TO alt_paper_control;
GRANT SELECT, INSERT ON public.paper_validation_stop_recovery TO alt_paper_control;
GRANT USAGE ON SEQUENCE public.audit_events_id_seq, public.audit_chain_heads_id_seq,
    public.trading_gates_id_seq TO alt_paper_control;

-- ── Executor grants (scripts/standing_executor_acl.sql) ─────────────────────
GRANT USAGE ON SCHEMA public TO alt_paper_executor;
GRANT SELECT ON public.accounts, public.trading_gates, public.paper_validation_epochs,
    public.mandates, public.standing_grants, public.standing_sleeves, public.reservations,
    public.external_action_slots, public.paper_validation_stop_recovery,
    public.strategy_activations, public.activation_runs, public.desk_scans,
    public.momentum_writes, public.momentum_run_positions, public.momentum_ranked_openings,
    public.risk_snapshots TO alt_paper_executor;
GRANT UPDATE (executor_lock) ON public.accounts, public.trading_gates TO alt_paper_executor;
GRANT SELECT, INSERT ON public.paper_validation_gates, public.paper_validation_tickets,
    public.standing_probes, public.standing_probe_samples, public.paper_validation_order_reads,
    public.alerts TO alt_paper_executor;
GRANT UPDATE (state) ON public.paper_validation_gates TO alt_paper_executor;
GRANT UPDATE (client_id) ON public.paper_validation_tickets TO alt_paper_executor;
GRANT USAGE ON SEQUENCE public.standing_probe_samples_seq_seq TO alt_paper_executor;
GRANT SELECT, INSERT ON public.momentum_risk_reads, public.momentum_worker_observations,
    public.momentum_oco_attempts TO alt_paper_executor;
GRANT INSERT ON public.momentum_writes, public.momentum_run_positions,
    public.momentum_ranked_openings, public.risk_snapshots TO alt_paper_executor;
GRANT UPDATE (state,observation) ON public.momentum_run_positions TO alt_paper_executor;
GRANT INSERT (alert_id,position_id), SELECT ON public.paper_executor_stops TO alt_paper_executor;
GRANT SELECT, INSERT ON public.dated_trial_checks TO alt_paper_executor;
GRANT INSERT(ticket,attempt,client_id,stage,outcome,http_status), SELECT(attempt)
    ON public.paper_entry_diagnostics TO alt_paper_executor;

-- ── Reader API grants ────────────────────────────────────────────────────────
GRANT SELECT ON public.standing_grants, public.mandates, public.standing_sleeves,
    public.momentum_run_positions, public.momentum_writes, public.momentum_ranked_openings,
    public.desk_scans, public.activation_runs, public.strategy_activations,
    public.alerts, public.momentum_worker_observations TO alt_paper_reader;

-- ── Remaining ACL scripts ────────────────────────────────────────────────────
-- validation_once_acl.sql
GRANT SELECT ON validation_once_reviews,validation_once_consents,validation_once_attempts
    TO alt_paper_control,alt_paper_executor;
GRANT INSERT(ref,native,desk,scope,body) ON validation_once_reviews TO alt_paper_control;
GRANT INSERT(ref,native,host_uid) ON validation_once_consents TO alt_paper_control;
GRANT INSERT(ref,client) ON validation_once_attempts TO alt_paper_executor;

-- protected_legacy_acl.sql
GRANT SELECT(id) ON momentum_writes TO alt_paper_control;

-- trading_approval (migration 0064 grants SELECT to PUBLIC; INSERT/UPDATE by role)
DO $$ BEGIN
  IF EXISTS (SELECT FROM pg_tables WHERE schemaname='public' AND tablename='trading_approval') THEN
    GRANT SELECT ON trading_approval TO PUBLIC;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='alt_paper_reader') THEN
      GRANT INSERT, UPDATE ON trading_approval TO alt_paper_reader;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='alt_paper_executor') THEN
      GRANT INSERT, UPDATE ON trading_approval TO alt_paper_executor;
    END IF;
  END IF;
END $$;
