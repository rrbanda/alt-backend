"""ALT-ORB-01: opening-range breakout schema — sessions, universe, ranges, signals, positions."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0066_orb_schema"
down_revision = "0065_validation_once"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. orb_sessions — one row per trading session × strategy version × scope
    op.create_table(
        "orb_sessions",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("session", sa.Date(), nullable=False),
        sa.Column("strategy_version", sa.Text(), nullable=False),
        sa.Column("config_digest", sa.Text(), nullable=False),
        sa.Column("feed", sa.Text(), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("frozen_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("universe_count", sa.Integer(), nullable=True),
        sa.Column("candidate_count", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
        sa.UniqueConstraint("session", "scope", "strategy_version", name="uq_orb_sessions_key"),
    )

    # 2. orb_universe — premarket eligible symbols for a session
    op.create_table(
        "orb_universe",
        sa.Column(
            "id",
            sa.BigInteger(),
            sa.Identity(always=True),
            primary_key=True,
        ),
        sa.Column("session_id", sa.Text(), sa.ForeignKey("orb_sessions.id"), nullable=False),
        sa.Column("symbol", sa.Text(), nullable=False),
        sa.Column("asset_id", sa.Text(), nullable=False),
        sa.Column("atr14", sa.Numeric(), nullable=False),
        sa.Column("adv20", sa.Numeric(), nullable=False),
        sa.Column("prior_close", sa.Numeric(), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
        sa.UniqueConstraint("session_id", "symbol", name="uq_orb_universe_symbol"),
    )

    # 3. orb_volume_baseline — 14-session opening-volume history per symbol × feed
    op.create_table(
        "orb_volume_baseline",
        sa.Column(
            "id",
            sa.BigInteger(),
            sa.Identity(always=True),
            primary_key=True,
        ),
        sa.Column("symbol", sa.Text(), nullable=False),
        sa.Column("session", sa.Date(), nullable=False),
        sa.Column("feed", sa.Text(), nullable=False),
        sa.Column("opening_volume", sa.BigInteger(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
        sa.UniqueConstraint("symbol", "session", "feed", name="uq_orb_volume_baseline_key"),
    )

    # 4. orb_opening_ranges — frozen 09:30–09:35 OR data per symbol
    op.create_table(
        "orb_opening_ranges",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("session_id", sa.Text(), sa.ForeignKey("orb_sessions.id"), nullable=False),
        sa.Column("symbol", sa.Text(), nullable=False),
        sa.Column("asset_id", sa.Text(), nullable=False),
        sa.Column("or_open", sa.Numeric(), nullable=False),
        sa.Column("or_high", sa.Numeric(), nullable=False),
        sa.Column("or_low", sa.Numeric(), nullable=False),
        sa.Column("or_close", sa.Numeric(), nullable=False),
        sa.Column("or_volume", sa.BigInteger(), nullable=False),
        sa.Column("rvol", sa.Numeric(), nullable=False),
        sa.Column("rvol_rank", sa.Integer(), nullable=True),
        sa.Column("is_bullish", sa.Boolean(), nullable=False),
        sa.Column("atr14", sa.Numeric(), nullable=False),
        sa.Column("entry_limit", sa.Numeric(), nullable=False),
        sa.Column("stop_reference", sa.Numeric(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("observed_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("finalized_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
        sa.UniqueConstraint("session_id", "symbol", name="uq_orb_opening_ranges_symbol"),
    )

    # 5. orb_signals — breakout signal events
    op.create_table(
        "orb_signals",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("session_id", sa.Text(), sa.ForeignKey("orb_sessions.id"), nullable=False),
        sa.Column("symbol", sa.Text(), nullable=False),
        sa.Column("signal_type", sa.Text(), nullable=False),
        sa.Column("or_high", sa.Numeric(), nullable=False),
        sa.Column("trigger_price", sa.Numeric(), nullable=False),
        sa.Column("trigger_time", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("observed_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("bid", sa.Numeric(), nullable=True),
        sa.Column("ask", sa.Numeric(), nullable=True),
        sa.Column("spread", sa.Numeric(), nullable=True),
        sa.Column("quantity", sa.Integer(), nullable=True),
        sa.Column("decision", sa.Text(), nullable=False),
        sa.Column("rejection_reason", sa.Text(), nullable=True),
        sa.Column("config_digest", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
    )

    # 6. orb_positions — per-position state machine
    op.create_table(
        "orb_positions",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("session_id", sa.Text(), sa.ForeignKey("orb_sessions.id"), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("symbol", sa.Text(), nullable=False),
        sa.Column("asset_id", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("signal_id", sa.Text(), sa.ForeignKey("orb_signals.id"), nullable=True),
        sa.Column("planned_quantity", sa.Integer(), nullable=False),
        sa.Column("planned_entry_price", sa.Numeric(), nullable=False),
        sa.Column("planned_stop_price", sa.Numeric(), nullable=False),
        sa.Column("planned_risk_usd", sa.Numeric(), nullable=False),
        sa.Column("actual_quantity", sa.Integer(), nullable=True),
        sa.Column("actual_avg_entry", sa.Numeric(), nullable=True),
        sa.Column("actual_stop_price", sa.Numeric(), nullable=True),
        sa.Column("actual_risk_usd", sa.Numeric(), nullable=True),
        sa.Column("broker_order_id", sa.Text(), nullable=True),
        sa.Column("stop_order_id", sa.Text(), nullable=True),
        sa.Column("realized_pnl_usd", sa.Numeric(), nullable=True),
        sa.Column("submitted_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("filled_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("protected_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("closed_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("observation", JSONB(), nullable=True),
        sa.Column("strategy_version", sa.Text(), nullable=False),
        sa.Column("config_digest", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
    )
    op.create_index("ix_orb_positions_session_symbol", "orb_positions", ["session_id", "symbol"])
    op.create_index("ix_orb_positions_state", "orb_positions", ["state"])

    # 7. orb_reservations — atomic cash/risk/symbol hold per position
    op.create_table(
        "orb_reservations",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("session_id", sa.Text(), sa.ForeignKey("orb_sessions.id"), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("account_id", sa.Text(), nullable=False),
        sa.Column("symbol", sa.Text(), nullable=False),
        sa.Column("cash_hold_usd", sa.Numeric(), nullable=False),
        sa.Column("risk_hold_usd", sa.Numeric(), nullable=False),
        sa.Column("notional_usd", sa.Numeric(), nullable=False),
        sa.Column("position_id", sa.Text(), sa.ForeignKey("orb_positions.id"), nullable=True),
        sa.Column("state", sa.Text(), nullable=False, server_default="PENDING"),
        sa.Column("released_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
    )

    # 8. orb_commands — order intent ledger; written before broker POST for idempotency
    op.create_table(
        "orb_commands",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("position_id", sa.Text(), sa.ForeignKey("orb_positions.id"), nullable=False),
        sa.Column("command_type", sa.Text(), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column("submitted_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("terminal_state", sa.Text(), nullable=True),
        sa.Column("terminal_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
    )


def downgrade() -> None:
    op.drop_table("orb_commands")
    op.drop_table("orb_reservations")
    op.drop_index("ix_orb_positions_state", table_name="orb_positions")
    op.drop_index("ix_orb_positions_session_symbol", table_name="orb_positions")
    op.drop_table("orb_positions")
    op.drop_table("orb_signals")
    op.drop_table("orb_volume_baseline")
    op.drop_table("orb_opening_ranges")
    op.drop_table("orb_universe")
    op.drop_table("orb_sessions")
