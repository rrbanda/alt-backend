-- Apply transactionally as schema administrator on the bound Paper database
-- after migration 0046. Requires a fresh, directly authenticated executor
-- login without role memberships. Does not create any owner grant or user.
-- ALT-MOM-01 tables (momentum, standing, validation, pilot, ...) were dropped by
-- migration 0078_drop_alt_mom_tables; their grants were removed with them.
GRANT USAGE ON SCHEMA public TO alt_paper_executor;
GRANT SELECT ON public.accounts, public.trading_gates, public.mandates, public.reservations,
    public.strategy_activations, public.activation_runs, public.desk_scans,
    public.risk_snapshots TO alt_paper_executor;
GRANT UPDATE (executor_lock) ON public.accounts, public.trading_gates TO alt_paper_executor;
GRANT SELECT, INSERT ON public.alerts TO alt_paper_executor;
GRANT INSERT ON public.risk_snapshots TO alt_paper_executor;
