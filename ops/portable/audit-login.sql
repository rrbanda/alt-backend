-- DBA installs once, in one transaction, with a generated SCRAM verifier.
CREATE ROLE alt_portable_audit LOGIN NOSUPERUSER NOCREATEROLE NOCREATEDB
    NOREPLICATION NOBYPASSRLS NOINHERIT PASSWORD :'scram';
ALTER ROLE alt_portable_audit SET default_transaction_read_only = on;
GRANT SELECT ON public.alembic_version, public.pilot_risk_epochs,
  public.paper_validation_epochs, public.standing_grants, public.pilot_pending_consents,
  public.pilot_pending_revocations, public.pilot_incident_proofs,
  public.momentum_writes, public.momentum_run_positions TO alt_portable_audit;
