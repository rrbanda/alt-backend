-- Apply transactionally as schema administrator on the bound Paper database
-- after migration 0046. Requires a fresh, directly authenticated executor
-- login without role memberships. Does not create any owner grant or user.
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
