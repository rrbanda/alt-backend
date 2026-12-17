"""drop_alt_mom_tables: remove the ALT-MOM-01 schema (strategy removed in #59).

ALT-MOM-01 was removed from the code on 2026-12-17 (624bd9d) and its tables were
kept on purpose until an approved migration. This is that migration.

Dropped: every table, view, trigger and function created by migrations
0037-0065 (the ALT-MOM-era migrations), plus objects the uncommitted
ops/portable/observer.sql may have installed on top of them. Nothing outside
that set is dropped:

- no CASCADE: drops are explicit and ordered (dependents first), so an unknown
  dependent object makes the migration fail and roll back instead of silently
  taking it with it;
- shared (kept) tables are not touched except for one MOM-only trigger,
  trading_gates.validation_gate_interlock, which writes into the dropped
  paper_validation_* tables and would break any later trading_gates write;
- MOM-era columns on kept tables (accounts.executor_lock,
  trading_gates.executor_lock, ticket_signers.serialization_lock,
  risk_snapshots.momentum_marks) stay: they live on shared tables;
- roles are cluster-level and are not dropped here.

No GRANT is needed: this migration creates no tables. setup_db.py grants only
ORB tables, none of which are dropped.

Forward-only. The data is restorable from the pre-deploy pg_dump that
ansible/deploy.yml takes (and verifies) before api's setup-db runs migrations,
and from the nightly db-maintenance dumps (see ops/DEPLOYMENT.md).

Revision ID: 0078_drop_alt_mom_tables
Revises: 0077_orb_liquidity_volume
"""
from alembic import op

revision = "0078_drop_alt_mom_tables"
down_revision = "0077_orb_liquidity_volume"
branch_labels = None
depends_on = None

# Dependents before the tables they reference (foreign keys between these tables).
DROPPED_TABLES = (
    "dated_trial_checks",
    "external_action_attempts",
    "external_action_events",
    "external_action_slots",
    "external_actions",
    "mechanical_claims_v2",
    "mechanical_revocations_v2",
    "mechanical_authority_v2",
    "mechanical_check_results",
    "mechanical_check_claims",
    "mechanical_observations_v2",
    "mechanical_pairs_v2",
    "momentum_equity_days",
    "momentum_native_minutes",
    "momentum_native_openings",
    "momentum_oco_attempts",
    "momentum_ranked_openings",
    "momentum_risk_reads",
    "momentum_worker_observations",
    "momentum_writes",
    "paper_executor_stops",
    "momentum_run_positions",
    "momentum_simulation_sessions",
    "paper_auto_once",
    "paper_entry_diagnostics",
    "paper_validation_epochs",
    "paper_validation_order_reads",
    "paper_validation_stop_recovery",
    "standing_probe_samples",
    "standing_probes",
    "paper_validation_tickets",
    "paper_validation_gates",
    "paper_validation_recovery_decisions",
    "pilot_cash_ties",
    "pilot_cost_receipts",
    "pilot_incident_proofs",
    "pilot_pending_revocations",
    "pilot_risk_epochs",
    "spy_reprice_responses",
    "spy_reprice_claims",
    "spy_reprice_consents",
    "pilot_pending_consents",
    "spy_smoke_events",
    "spy_smoke_approval",
    "standing_grants",
    "validation_once_attempts",
    "validation_once_consents",
    "validation_once_reviews",
    "standing_sleeves",
    "trading_approval",
)

DROPPED_VIEWS = ("paper_validation_handoff_status",)

# Trigger functions created by 0037-0065. After the tables (and the one trigger on
# trading_gates) are gone, nothing calls them.
DROPPED_FUNCTIONS = (
    "apply_executor_stop()",
    "check_pilot_pending_grant()",
    "check_successor_parent_cutoff()",
    "distinguish_smoke_incident()",
    "invalidate_validation_gate()",
    "mechanical_authority_origin()",
    "mechanical_check_writer()",
    "mechanical_claim_binding()",
    "mechanical_pair_binding()",
    "project_epoch_account_sync()",
    "require_forward_risk_epoch()",
    "retain_momentum_oco()",
    "retain_ranked_momentum()",
    "retain_stop_epoch()",
    "spy_incident_stop()",
    "standing_grant_edit()",
    "validation_ticket_guard()",
)


def upgrade() -> None:
    # MOM-only trigger on a kept table (it writes into paper_validation_*).
    op.execute("DROP TRIGGER IF EXISTS validation_gate_interlock ON public.trading_gates")
    # Objects ops/portable/observer.sql may have installed (not created by any migration).
    op.execute(
        "DROP FUNCTION IF EXISTS risk_capture.append_minute(text, timestamptz, jsonb)"
    )
    op.execute("DROP VIEW IF EXISTS risk_capture.bound")
    op.execute("DROP SCHEMA IF EXISTS risk_capture")
    for view in DROPPED_VIEWS:
        op.execute(f"DROP VIEW IF EXISTS public.{view}")
    for table in DROPPED_TABLES:
        op.execute(f"DROP TABLE IF EXISTS public.{table}")
    for function in DROPPED_FUNCTIONS:
        op.execute(f"DROP FUNCTION IF EXISTS public.{function}")


def downgrade() -> None:
    raise NotImplementedError(
        "0078 is forward-only: restore the ALT-MOM tables from the pre-deploy pg_dump "
        "(~/.altoguarda/backups/pre-deploy-*.dump) with pg_restore -t/-n as needed"
    )
