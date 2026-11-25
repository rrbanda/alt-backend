GRANT SELECT ON pilot_risk_epochs TO alt_paper_control,alt_paper_executor;
GRANT INSERT(scope,desk,native,consent,ref,baseline) ON pilot_risk_epochs TO alt_paper_control;
GRANT SELECT ON momentum_risk_reads,risk_snapshots TO alt_paper_control;
GRANT SELECT, INSERT(native,ref,body) ON pilot_cost_receipts TO alt_paper_control,alt_paper_executor;
GRANT USAGE ON SEQUENCE pilot_cost_receipts_seq_seq TO alt_paper_control,alt_paper_executor;
GRANT SELECT ON pilot_cash_ties TO alt_paper_executor,alt_paper_control;
GRANT INSERT(consent,observation,ref,body) ON pilot_cash_ties TO alt_paper_control;
