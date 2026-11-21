-- Dedicated local CLI and service API logins, no role memberships.
-- Run via migration admin, never from an executor or API process.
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
-- Emergency freeze and its existing epoch/ticket trigger.
GRANT INSERT, UPDATE (gate_status,updated_by) ON public.trading_gates TO alt_paper_control;
GRANT INSERT, UPDATE (generation) ON public.paper_validation_epochs TO alt_paper_control;
GRANT SELECT ON public.paper_validation_gates, public.paper_validation_tickets TO alt_paper_control;
GRANT UPDATE (state) ON public.paper_validation_gates TO alt_paper_control;
GRANT SELECT, INSERT ON public.paper_validation_stop_recovery TO alt_paper_control;
GRANT USAGE ON SEQUENCE public.audit_events_id_seq, public.audit_chain_heads_id_seq,
    public.trading_gates_id_seq TO alt_paper_control;
