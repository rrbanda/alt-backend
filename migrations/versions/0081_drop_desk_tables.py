"""drop_desk_tables: remove the desk-era schema (the desk API was removed on 2026-12-18).

The desk API (routers, services, schemas) was deleted from the code on 2026-12-18; its
ORM models and tables were kept until the restored data was checked. This migration drops
every non-ORB table (66), their trigger functions, and nothing else:

- one DROP TABLE statement without CASCADE: foreign keys among the dropped tables are fine,
  but any dependent object outside this set (a view, an ORB foreign key) makes the
  migration fail and roll back instead of silently taking it with it;
- ORB objects stay: every orb_* table, the orb_retention_summary view and
  orb_archive_old_sessions(); no orb_* table references a dropped table;
- roles are cluster-level and are not dropped here.

No GRANT is needed: this migration creates nothing. setup_db.py grants only ORB tables.

Forward-only. The data is restorable from the pre-deploy pg_dump that ansible/deploy.yml
takes (and verifies) before setup-db runs migrations, and from the nightly db-maintenance
dumps (see ops/DEPLOYMENT.md).

Revision ID: 0081_drop_desk_tables
Revises: 0080_orb_signal_lever_effects
"""
from alembic import op

revision = "0081_drop_desk_tables"
down_revision = "0080_orb_signal_lever_effects"
branch_labels = None
depends_on = None

DROPPED_TABLES = (
    "accounts",
    "activation_runs",
    "activity_events",
    "alerts",
    "auction_attempts",
    "audit_chain_heads",
    "audit_events",
    "backtests",
    "basic_observations",
    "book_snapshots",
    "briefings",
    "chat_messages",
    "chat_threads",
    "day_funding_deliveries",
    "day_review_preflights",
    "day_universes",
    "decision_replays",
    "desk_command_results",
    "desk_scans",
    "employer_plans",
    "entry_releases",
    "holdings",
    "job_leases",
    "managed_entries",
    "mandates",
    "opening_jobs",
    "opening_preflights",
    "order_projections",
    "order_wal_events",
    "paper_probe_claims",
    "participant_decisions",
    "participant_import_terms",
    "participant_sources",
    "paycheck_batches",
    "paycheck_lines",
    "plan_balance_values",
    "plan_comparisons",
    "plan_elections",
    "plan_funds",
    "plan_receipts",
    "protection_lots",
    "rebalance_legs",
    "rebalance_plans",
    "reconciliations",
    "registered_research_windows",
    "research_trials",
    "reservations",
    "risk_snapshots",
    "scan_runs",
    "sec_batches",
    "sec_filing_index",
    "sec_universes",
    "settlements",
    "signals",
    "strategies",
    "strategy_activations",
    "strategy_agent_runs",
    "strategy_evaluations",
    "strategy_grant_charges",
    "tax_lots",
    "ticket_claims",
    "ticket_legs",
    "ticket_signers",
    "tickets",
    "trading_gates",
    "wealth_decisions",
)

# Trigger functions of the dropped tables; nothing else calls them.
DROPPED_FUNCTIONS = (
    "reject_ticket_claim_change()",
    "protect_frozen_ticket()",
    "protect_frozen_leg()",
    "reject_replay_change()",
    "protect_stop_terms()",
    "retain_basic_observation()",
    "retain_entry_release()",
    "invalidate_signal_id_release()",
    "invalidate_scan_id_release()",
    "invalidate_strategy_id_release()",
    "revoke_trial_dispatch()",
    "stamp_eval_terminal()",
    "protect_day_handoff()",
    "protect_selection_clocks()",
)


def upgrade() -> None:
    op.execute("DROP TABLE IF EXISTS " + ", ".join(f"public.{t}" for t in DROPPED_TABLES))
    for function in DROPPED_FUNCTIONS:
        op.execute(f"DROP FUNCTION IF EXISTS public.{function}")


def downgrade() -> None:
    raise NotImplementedError(
        "0081 is forward-only: restore the desk tables from the pre-deploy pg_dump "
        "(~/.altoguarda/backups/pre-deploy-*.dump) with pg_restore -t as needed"
    )
