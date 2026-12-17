-- Dedicated local CLI and service API logins, no role memberships.
-- Run via migration admin, never from an executor or API process.
-- ALT-MOM-01 tables (momentum, standing, validation, pilot, ...) were dropped by
-- migration 0078_drop_alt_mom_tables; their grants were removed with them.
GRANT USAGE ON SCHEMA public TO alt_paper_control, alt_paper_reader;
GRANT SELECT ON public.accounts, public.trading_gates TO alt_paper_control, alt_paper_reader;
GRANT SELECT ON public.alerts, public.reservations TO alt_paper_control;
GRANT SELECT, INSERT ON public.mandates, public.audit_events, public.audit_chain_heads
    TO alt_paper_control;
GRANT UPDATE (latest_sequence,latest_hash,latest_event_id,updated_at) ON public.audit_chain_heads TO alt_paper_control;
GRANT UPDATE (executor_lock) ON public.accounts TO alt_paper_control;
-- Emergency freeze.
GRANT INSERT, UPDATE (gate_status,updated_by) ON public.trading_gates TO alt_paper_control;
GRANT USAGE ON SEQUENCE public.audit_events_id_seq, public.audit_chain_heads_id_seq,
    public.trading_gates_id_seq TO alt_paper_control;
