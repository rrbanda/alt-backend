-- Apply once to the restored desk. This role has no order, grant or stop writes.
CREATE ROLE alt_paper_scanner LOGIN NOINHERIT NOSUPERUSER NOCREATEROLE NOCREATEDB;
GRANT SELECT ON accounts,strategy_activations,activation_runs,desk_scans,activity_events
    TO alt_paper_scanner;
GRANT UPDATE(next_check,active) ON strategy_activations TO alt_paper_scanner;
GRANT INSERT, UPDATE(observed,result,scan_id) ON activation_runs TO alt_paper_scanner;
GRANT INSERT ON desk_scans,activity_events TO alt_paper_scanner;
