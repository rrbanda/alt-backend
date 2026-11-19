"""WP02-WP08 tables: accounts, holdings, book, mandate, employer plans,
paycheck, rebalance, strategy, signal, backtest, risk, ticket, order WAL,
alert, briefing, chat, activity, reconciliation, settlement.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-18

All financial columns use numeric(38,18) with named unit (C2).
Audit chain on order_wal_events is append-only (C3).
No singleton trading_controls (C7 — from 0001).
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: Union[str, None] = "0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_N = "NUMERIC(38,18)"


def upgrade() -> None:
    # --- Accounts ---
    op.create_table(
        "accounts",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("type", sa.String(32), nullable=False),
        sa.Column("name", sa.String(256), nullable=False),
        sa.Column("broker_account_ref", sa.String(256), nullable=True),
        sa.Column("sync_status", sa.String(32), nullable=False, server_default="PENDING"),
        sa.Column("connected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("disconnected_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("scope", "broker_account_ref", name="uq_account_scope_ref"),
        sa.CheckConstraint(
            "type IN ('IRA_TRADITIONAL','IRA_ROTH','TAXABLE','PLAN_401K','OTHER')",
            name="ck_account_type",
        ),
        sa.CheckConstraint(
            "sync_status IN ('PENDING','SYNCED','STALE','ERROR','DISCONNECTED')",
            name="ck_account_sync_status",
        ),
    )
    op.create_index("ix_accounts_scope", "accounts", ["scope"])

    # --- Holdings ---
    op.create_table(
        "holdings",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("account_id", sa.String(64), sa.ForeignKey("accounts.id"), nullable=False),
        sa.Column("instrument_id", sa.String(128), nullable=False),
        sa.Column("display_ticker", sa.String(32), nullable=True),
        sa.Column("quantity", sa.Numeric(38, 18), nullable=False),          # unit: shares
        sa.Column("cost_basis", sa.Numeric(38, 18), nullable=False),        # unit: USD/share
        sa.Column("as_of_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source_id", sa.String(256), nullable=False),
        sa.Column("classification", sa.String(32), nullable=True),
        sa.UniqueConstraint(
            "scope", "account_id", "instrument_id", "source_id",
            name="uq_holding_scope_acct_instr_src",
        ),
    )
    op.create_index("ix_holdings_scope", "holdings", ["scope"])
    op.create_index("ix_holdings_account_id", "holdings", ["account_id"])

    # --- Tax lots ---
    op.create_table(
        "tax_lots",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("holding_id", sa.String(64), sa.ForeignKey("holdings.id"), nullable=False),
        sa.Column("lot_date", sa.DateTime(timezone=True), nullable=False),
        sa.Column("quantity", sa.Numeric(38, 18), nullable=False),              # unit: shares
        sa.Column("cost_basis_per_share", sa.Numeric(38, 18), nullable=False),  # unit: USD/share
    )
    op.create_index("ix_tax_lots_holding_id", "tax_lots", ["holding_id"])

    # --- Book snapshots ---
    op.create_table(
        "book_snapshots",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("account_id", sa.String(64), sa.ForeignKey("accounts.id"), nullable=False),
        sa.Column("source_id", sa.String(256), nullable=False),
        sa.Column("file_digest", sa.String(128), nullable=False),
        sa.Column("snapshot_type", sa.String(8), nullable=False),
        sa.Column("as_of_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("received_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("effective_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("control_total", sa.Numeric(38, 18), nullable=True),   # unit: USD
        sa.Column("matched", sa.Boolean, nullable=False, server_default="false"),
        sa.Column("superseded_by", sa.String(64), nullable=True),
        sa.CheckConstraint("snapshot_type IN ('FULL','DELTA')", name="ck_snapshot_type"),
    )
    op.create_index("ix_book_snapshots_scope", "book_snapshots", ["scope"])
    op.create_index("ix_book_snapshots_file_digest", "book_snapshots", ["file_digest"])

    # --- Mandates ---
    op.create_table(
        "mandates",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("targets", sa.Text, nullable=False),
        sa.Column("drift_threshold_pct", sa.Numeric(38, 18), nullable=False),  # unit: percentage points
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("confirmed_by", sa.String(256), nullable=False),
        sa.UniqueConstraint("scope", "revision", name="uq_mandate_scope_revision"),
    )
    op.create_index("ix_mandates_scope", "mandates", ["scope"])

    # --- Employer plans ---
    op.create_table(
        "employer_plans",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("account_id", sa.String(64), sa.ForeignKey("accounts.id"), nullable=False),
        sa.Column("provider", sa.String(128), nullable=False),
        sa.Column("plan_name", sa.String(256), nullable=False),
        sa.Column("plan_type", sa.String(64), nullable=False),
    )
    op.create_index("ix_employer_plans_scope", "employer_plans", ["scope"])

    op.create_table(
        "plan_funds",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("plan_id", sa.String(64), sa.ForeignKey("employer_plans.id"), nullable=False),
        sa.Column("fund_id", sa.String(128), nullable=False),   # plan-scoped, not ticker
        sa.Column("display_name", sa.String(256), nullable=False),
        sa.Column("asset_class", sa.String(64), nullable=False),
        sa.Column("min_increment", sa.Numeric(38, 18), nullable=False),  # unit: USD
        sa.UniqueConstraint("plan_id", "fund_id", name="uq_plan_fund"),
    )

    op.create_table(
        "plan_elections",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("plan_id", sa.String(64), sa.ForeignKey("employer_plans.id"), nullable=False),
        sa.Column("participant_type", sa.String(16), nullable=False),
        sa.Column("fund_id", sa.String(128), nullable=False),
        sa.Column("fraction", sa.Numeric(38, 18), nullable=False),  # unit: fraction
        sa.Column("effective_date", sa.Date, nullable=True),
        sa.UniqueConstraint("plan_id", "participant_type", "fund_id", name="uq_plan_election"),
        sa.CheckConstraint(
            "participant_type IN ('EMPLOYEE','EMPLOYER')", name="ck_participant_type"
        ),
    )

    # --- Paycheck ---
    op.create_table(
        "paycheck_batches",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("plan_id", sa.String(64), sa.ForeignKey("employer_plans.id"), nullable=False),
        sa.Column("batch_ref", sa.String(256), nullable=False),
        sa.Column("payroll_total", sa.Numeric(38, 18), nullable=True),   # unit: USD
        sa.Column("source_completeness", sa.String(32), nullable=False, server_default="PARTIAL"),
        sa.Column("verdict", sa.String(32), nullable=False, server_default="NEEDS_EVIDENCE"),
        sa.Column("as_of_utc", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "verdict IN ('AWAITING_POSTING','POSTING_MATCHED','POSTING_DISCREPANCY','NEEDS_EVIDENCE')",
            name="ck_paycheck_verdict",
        ),
    )
    op.create_index("ix_paycheck_batches_plan_id", "paycheck_batches", ["plan_id"])

    op.create_table(
        "paycheck_lines",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("batch_id", sa.String(64), sa.ForeignKey("paycheck_batches.id"), nullable=False),
        sa.Column("participant_type", sa.String(16), nullable=False),
        sa.Column("fund_id", sa.String(128), nullable=False),
        sa.Column("amount", sa.Numeric(38, 18), nullable=False),   # unit: USD
        sa.Column("finalized", sa.Boolean, nullable=False, server_default="false"),
        sa.CheckConstraint(
            "participant_type IN ('EMPLOYEE','EMPLOYER')", name="ck_paycheck_line_participant"
        ),
    )
    op.create_index("ix_paycheck_lines_batch_id", "paycheck_lines", ["batch_id"])

    # --- Strategies & signals ---
    op.create_table(
        "strategies",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("version", sa.String(32), nullable=False),
        sa.Column("description", sa.Text, nullable=False, server_default=""),
        sa.Column("status", sa.String(32), nullable=False, server_default="RESEARCH_ONLY"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.CheckConstraint(
            "status IN ('RESEARCH_ONLY','PAPER_ELIGIBLE','LIVE_ELIGIBLE')",
            name="ck_strategy_status",
        ),
    )

    op.create_table(
        "scan_runs",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("strategy_id", sa.String(64), sa.ForeignKey("strategies.id"), nullable=False),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="RUNNING"),
        sa.Column("candidate_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("stale", sa.Boolean, nullable=False, server_default="false"),
        sa.CheckConstraint(
            "status IN ('RUNNING','COMPLETED','FAILED','STALE')", name="ck_scan_status"
        ),
    )
    op.create_index("ix_scan_runs_scope", "scan_runs", ["scope"])
    op.create_index("ix_scan_runs_strategy_id", "scan_runs", ["strategy_id"])

    op.create_table(
        "signals",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scan_run_id", sa.String(64), sa.ForeignKey("scan_runs.id"), nullable=False),
        sa.Column("instrument_id", sa.String(128), nullable=False),
        sa.Column("display_ticker", sa.String(32), nullable=False),
        sa.Column("sue", sa.Numeric(38, 18), nullable=False),                     # unit: std devs
        sa.Column("entry_reference_price", sa.Numeric(38, 18), nullable=False),   # unit: USD/share
        sa.Column("stop_price", sa.Numeric(38, 18), nullable=False),              # unit: USD/share
        sa.Column("proposed_bound", sa.Numeric(38, 18), nullable=False),          # unit: USD/share
        sa.Column("session_window", sa.String(32), nullable=False),
        sa.Column("eligibility_status", sa.String(32), nullable=False),
        sa.Column("ineligibility_reason", sa.Text, nullable=True),
        sa.CheckConstraint(
            "eligibility_status IN ('ELIGIBLE','INELIGIBLE','ENTRY_GAP_EXCEEDED',"
            "'DATA_UNAVAILABLE','INSUFFICIENT_HISTORY','PRE_ANNOUNCEMENT')",
            name="ck_signal_eligibility",
        ),
    )
    op.create_index("ix_signals_scan_run_id", "signals", ["scan_run_id"])

    op.create_table(
        "backtests",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("strategy_id", sa.String(64), sa.ForeignKey("strategies.id"), nullable=False),
        sa.Column("dataset_hash", sa.String(128), nullable=False),
        sa.Column("date_range_start", sa.Date, nullable=False),
        sa.Column("date_range_end", sa.Date, nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="PENDING"),
        sa.Column("gross_return", sa.Numeric(38, 18), nullable=True),   # unit: USD
        sa.Column("net_return", sa.Numeric(38, 18), nullable=True),     # unit: USD
        sa.Column("net_r", sa.Numeric(38, 18), nullable=True),          # unit: fraction
        sa.Column("report_id", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.CheckConstraint(
            "status IN ('PENDING','RUNNING','COMPLETED','FAILED')", name="ck_backtest_status"
        ),
    )
    op.create_index("ix_backtests_strategy_id", "backtests", ["strategy_id"])

    # --- Risk ---
    op.create_table(
        "risk_snapshots",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("equity_usd", sa.Numeric(38, 18), nullable=False),           # unit: USD
        sa.Column("household_equity_usd", sa.Numeric(38, 18), nullable=False), # unit: USD
        sa.Column("sector_caps", sa.Text, nullable=False, server_default="{}"),
        sa.Column("existing_sector_usd", sa.Text, nullable=False, server_default="{}"),
        sa.Column("pending_reserves", sa.Text, nullable=False, server_default="{}"),
        sa.Column("risk_fraction", sa.Numeric(38, 18), nullable=False),        # unit: fraction
        sa.Column("as_of_utc", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_risk_snapshots_scope", "risk_snapshots", ["scope"])

    # --- Tickets (must come before reservations and order_wal_events) ---
    op.create_table(
        "tickets",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("signal_id", sa.String(64), sa.ForeignKey("signals.id"), nullable=True),
        sa.Column("strategy_version", sa.String(32), nullable=True),
        sa.Column("instrument_id", sa.String(128), nullable=False),
        sa.Column("display_ticker", sa.String(32), nullable=False),
        sa.Column("channel", sa.String(16), nullable=True),
        sa.Column("status", sa.String(32), nullable=False, server_default="OPEN"),
        sa.Column("bound_price", sa.Numeric(38, 18), nullable=False),    # unit: USD/share
        sa.Column("stop_price", sa.Numeric(38, 18), nullable=False),     # unit: USD/share
        sa.Column("proposed_shares", sa.Numeric(38, 18), nullable=False), # unit: shares
        sa.Column("authorized_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("idempotency_key", sa.String(256), nullable=False),
        sa.Column("source_revision", sa.String(64), nullable=True),
        sa.Column("mandate_revision", sa.Integer, nullable=True),
        sa.Column("snapshot_revision", sa.String(64), nullable=True),
        sa.Column("risk_snapshot_id", sa.String(64),
                  sa.ForeignKey("risk_snapshots.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.UniqueConstraint("scope", "idempotency_key", name="uq_ticket_idempotency"),
        sa.CheckConstraint(
            "channel IS NULL OR channel IN ('MANUAL','GATEWAY')", name="ck_ticket_channel"
        ),
        sa.CheckConstraint(
            "status IN ('OPEN','MANUAL_CLAIMED','GATEWAY_CLAIMED','AUTHORIZED',"
            "'DECLINED','EXPIRED','PENDING_CLEARANCE','RETIRED')",
            name="ck_ticket_status",
        ),
    )
    op.create_index("ix_tickets_scope", "tickets", ["scope"])

    op.create_table(
        "ticket_legs",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("ticket_id", sa.String(64), sa.ForeignKey("tickets.id"), nullable=False),
        sa.Column("account_id", sa.String(64), sa.ForeignKey("accounts.id"), nullable=False),
        sa.Column("side", sa.String(8), nullable=False),
        sa.Column("quantity", sa.Numeric(38, 18), nullable=False),  # unit: shares
        sa.Column("intent_id", sa.String(64), nullable=True),
        sa.CheckConstraint("side IN ('BUY','SELL')", name="ck_ticket_leg_side"),
    )
    op.create_index("ix_ticket_legs_ticket_id", "ticket_legs", ["ticket_id"])

    # --- Reservations ---
    op.create_table(
        "reservations",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("ticket_id", sa.String(64), sa.ForeignKey("tickets.id"), nullable=False),
        sa.Column("leg_id", sa.String(64), nullable=True),
        sa.Column("account_id", sa.String(64), sa.ForeignKey("accounts.id"), nullable=False),
        sa.Column("sector", sa.String(64), nullable=False),
        sa.Column("reserved_shares", sa.Numeric(38, 18), nullable=False),  # unit: shares
        sa.Column("reserved_usd", sa.Numeric(38, 18), nullable=False),     # unit: USD
        sa.Column("status", sa.String(16), nullable=False, server_default="ACTIVE"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.CheckConstraint(
            "status IN ('ACTIVE','RELEASED','CANCELLED')", name="ck_reservation_status"
        ),
    )
    op.create_index("ix_reservations_scope", "reservations", ["scope"])
    op.create_index("ix_reservations_ticket_id", "reservations", ["ticket_id"])

    # --- Order WAL (append-only, C3) ---
    op.create_table(
        "order_wal_events",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("leg_id", sa.String(64), sa.ForeignKey("ticket_legs.id"), nullable=False),
        sa.Column("event_type", sa.String(32), nullable=False),
        sa.Column("quantity", sa.Numeric(38, 18), nullable=True),    # unit: shares
        sa.Column("price", sa.Numeric(38, 18), nullable=True),       # unit: USD/share
        sa.Column("broker_ref", sa.String(256), nullable=True),
        sa.Column("fee", sa.Numeric(38, 18), nullable=True),         # unit: USD
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.CheckConstraint(
            "event_type IN ('INTENT','DISPATCH_STARTED','FILL','PARTIAL_FILL',"
            "'REJECT','UNKNOWN','BUST','CORRECTION')",
            name="ck_wal_event_type",
        ),
    )
    op.create_index("ix_wal_events_scope", "order_wal_events", ["scope"])
    op.create_index("ix_wal_events_leg_id", "order_wal_events", ["leg_id"])
    # Deny UPDATE/DELETE on WAL for the app role (C3)
    op.execute(
        "DO $$ BEGIN "
        "IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'alt_app') THEN "
        "REVOKE UPDATE, DELETE ON order_wal_events FROM alt_app; "
        "END IF; "
        "END $$"
    )

    op.create_table(
        "order_projections",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("leg_id", sa.String(64), sa.ForeignKey("ticket_legs.id"),
                  nullable=False, unique=True),
        sa.Column("status", sa.String(32), nullable=False, server_default="INTENT"),
        sa.Column("confirmed_quantity", sa.Numeric(38, 18), nullable=False,
                  server_default="0"),                                        # unit: shares
        sa.Column("broker_ref", sa.String(256), nullable=True),
        sa.Column("protection_status", sa.String(32), nullable=True),
        sa.Column("reconciliation_status", sa.String(32), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.UniqueConstraint("leg_id", name="uq_order_projection_leg"),
        sa.CheckConstraint(
            "status IN ('INTENT','DISPATCHED','FILLED','PARTIAL_FILL',"
            "'REJECTED','UNKNOWN','CANCELLED')",
            name="ck_order_projection_status",
        ),
    )

    # --- Rebalance plans ---
    op.create_table(
        "rebalance_plans",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("mandate_revision", sa.Integer, nullable=False),
        sa.Column("snapshot_id", sa.String(64), sa.ForeignKey("book_snapshots.id"), nullable=False),
        sa.Column("config_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="DRAFT"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("feasible", sa.Boolean, nullable=False, server_default="true"),
        sa.Column("infeasibility_reason", sa.Text, nullable=True),
        sa.CheckConstraint(
            "status IN ('DRAFT','ACCEPTED','SUPERSEDED','EXPIRED')",
            name="ck_rebalance_status",
        ),
    )
    op.create_index("ix_rebalance_plans_scope", "rebalance_plans", ["scope"])

    op.create_table(
        "rebalance_legs",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("plan_id", sa.String(64), sa.ForeignKey("rebalance_plans.id"), nullable=False),
        sa.Column("account_id", sa.String(64), sa.ForeignKey("accounts.id"), nullable=False),
        sa.Column("account_type", sa.String(32), nullable=False),
        sa.Column("fund_id", sa.String(128), nullable=True),
        sa.Column("instrument_id", sa.String(128), nullable=True),
        sa.Column("side", sa.String(16), nullable=False),
        sa.Column("amount", sa.Numeric(38, 18), nullable=False),    # unit: USD
        sa.Column("instruction_type", sa.String(32), nullable=False),
        sa.Column("tax_impact", sa.String(16), nullable=False, server_default="NONE"),
        sa.CheckConstraint("side IN ('BUY','SELL','EXCHANGE')", name="ck_leg_side"),
        sa.CheckConstraint(
            "instruction_type IN ('ORDER','MANUAL_INSTRUCTION','EXCHANGE')",
            name="ck_leg_instruction_type",
        ),
        sa.CheckConstraint(
            "tax_impact IN ('NONE','GAIN','LOSS','UNKNOWN')", name="ck_leg_tax_impact"
        ),
    )
    op.create_index("ix_rebalance_legs_plan_id", "rebalance_legs", ["plan_id"])

    op.create_table(
        "plan_receipts",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("plan_id", sa.String(64), sa.ForeignKey("rebalance_plans.id"), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="AWAITING_EVIDENCE"),
        sa.Column("evidence_ref", sa.String(256), nullable=True),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.CheckConstraint(
            "status IN ('AWAITING_EVIDENCE','STATEMENT_SUPPORTED','DISCREPANCY','PARTIAL')",
            name="ck_receipt_status",
        ),
    )
    op.create_index("ix_plan_receipts_plan_id", "plan_receipts", ["plan_id"])

    # --- Alerts ---
    op.create_table(
        "alerts",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("account_id", sa.String(64), sa.ForeignKey("accounts.id"), nullable=True),
        sa.Column("alert_type", sa.String(64), nullable=False),
        sa.Column("severity", sa.String(16), nullable=False, server_default="INFO"),
        sa.Column("message", sa.Text, nullable=False),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.CheckConstraint(
            "severity IN ('INFO','WARNING','CRITICAL')", name="ck_alert_severity"
        ),
    )
    op.create_index("ix_alerts_scope", "alerts", ["scope"])

    # --- Briefings ---
    op.create_table(
        "briefings",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("title", sa.String(512), nullable=False),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("publisher_id", sa.String(256), nullable=False),
    )
    op.create_index("ix_briefings_scope", "briefings", ["scope"])

    # --- Chat ---
    op.create_table(
        "chat_threads",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("subject", sa.String(512), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
    )
    op.create_index("ix_chat_threads_scope", "chat_threads", ["scope"])

    op.create_table(
        "chat_messages",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("thread_id", sa.String(64), sa.ForeignKey("chat_threads.id"), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("content", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.CheckConstraint("role IN ('USER','ASSISTANT')", name="ck_chat_role"),
    )
    op.create_index("ix_chat_messages_thread_id", "chat_messages", ["thread_id"])

    # --- Activity ---
    op.create_table(
        "activity_events",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("account_id", sa.String(64), sa.ForeignKey("accounts.id"), nullable=True),
        sa.Column("event_type", sa.String(64), nullable=False),
        sa.Column("description", sa.Text, nullable=False),
        sa.Column("reference_id", sa.String(64), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
    )
    op.create_index("ix_activity_events_scope", "activity_events", ["scope"])

    # --- Reconciliation ---
    op.create_table(
        "reconciliations",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("account_id", sa.String(64), sa.ForeignKey("accounts.id"), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="PENDING"),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("result", sa.Text, nullable=True),
        sa.CheckConstraint(
            "status IN ('PENDING','RUNNING','COMPLETED','FAILED')",
            name="ck_reconciliation_status",
        ),
    )
    op.create_index("ix_reconciliations_scope", "reconciliations", ["scope"])

    # --- Settlement ---
    op.create_table(
        "settlements",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("scope", sa.String(256), nullable=False),
        sa.Column("account_id", sa.String(64), sa.ForeignKey("accounts.id"), nullable=False),
        sa.Column("instrument_id", sa.String(128), nullable=False),
        sa.Column("quantity", sa.Numeric(38, 18), nullable=False),  # unit: shares
        sa.Column("settle_date", sa.Date, nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="PENDING"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.CheckConstraint(
            "status IN ('PENDING','SETTLED','FAILED','DISPUTED')",
            name="ck_settlement_status",
        ),
    )
    op.create_index("ix_settlements_scope", "settlements", ["scope"])


def downgrade() -> None:
    for tbl in [
        "settlements", "reconciliations", "activity_events",
        "chat_messages", "chat_threads", "briefings", "alerts",
        "plan_receipts", "rebalance_legs", "rebalance_plans",
        "order_projections", "order_wal_events", "reservations",
        "ticket_legs", "tickets",
        "risk_snapshots", "backtests", "signals", "scan_runs", "strategies",
        "paycheck_lines", "paycheck_batches",
        "plan_elections", "plan_funds", "employer_plans",
        "mandates", "book_snapshots", "tax_lots", "holdings", "accounts",
    ]:
        op.drop_table(tbl)
