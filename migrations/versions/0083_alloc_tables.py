"""alloc_*: ledger tables for the monthly ETF allocator (D2 balanced trend).

The allocator (app/allocator, role "allocator") shares the paper account with ALT-ORB-01 but
keeps its own record: one rebalance per month, its orders, a daily ledger of holdings, cash
and NAV, and the cash dividends it credits itself (Alpaca paper does not simulate dividends).

Revision ID: 0083_alloc_tables
Revises: 0082_orb_control_events
"""
from alembic import op

revision = "0083_alloc_tables"
down_revision = "0082_orb_control_events"
branch_labels = None
depends_on = None

TABLES = ("alloc_rebalances", "alloc_orders", "alloc_ledger", "alloc_dividends")


def upgrade() -> None:
    op.execute("""
        CREATE TABLE alloc_rebalances (
            id             text PRIMARY KEY,
            strategy       text NOT NULL,
            month          text NOT NULL,
            signal_date    date NOT NULL,
            signals        jsonb NOT NULL,
            weights        jsonb NOT NULL,
            target_shares  jsonb NOT NULL,
            nav_usd        numeric NOT NULL,
            status         text NOT NULL,
            created_at     timestamptz NOT NULL DEFAULT clock_timestamp(),
            CONSTRAINT uq_alloc_rebalances_month UNIQUE (strategy, month),
            CONSTRAINT ck_alloc_rebalances_status CHECK (status IN ('submitting', 'submitted'))
        )
    """)
    op.execute("""
        CREATE TABLE alloc_orders (
            client_order_id   text PRIMARY KEY,
            rebalance_id      text NOT NULL REFERENCES alloc_rebalances(id),
            symbol            text NOT NULL,
            side              text NOT NULL,
            qty               integer NOT NULL,
            broker_order_id   text,
            status            text NOT NULL,
            filled_qty        integer,
            filled_avg_price  numeric,
            applied_on        date,
            submitted_at      timestamptz,
            updated_at        timestamptz NOT NULL DEFAULT clock_timestamp(),
            CONSTRAINT ck_alloc_orders_side CHECK (side IN ('buy', 'sell')),
            CONSTRAINT ck_alloc_orders_qty CHECK (qty > 0)
        )
    """)
    op.execute("""
        CREATE TABLE alloc_ledger (
            strategy          text NOT NULL,
            day               date NOT NULL,
            holdings          jsonb NOT NULL,
            cash_usd          numeric NOT NULL,
            market_value_usd  numeric NOT NULL,
            dividends_usd     numeric NOT NULL DEFAULT 0,
            nav_usd           numeric NOT NULL,
            created_at        timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (strategy, day)
        )
    """)
    op.execute("""
        CREATE TABLE alloc_dividends (
            strategy    text NOT NULL,
            symbol      text NOT NULL,
            ex_date     date NOT NULL,
            rate        numeric NOT NULL,
            shares      integer NOT NULL,
            amount_usd  numeric NOT NULL,
            created_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (strategy, symbol, ex_date)
        )
    """)
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'alt_paper_executor') THEN
                GRANT SELECT, INSERT, UPDATE ON public.alloc_rebalances, public.alloc_orders,
                    public.alloc_ledger, public.alloc_dividends TO alt_paper_executor;
            END IF;
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'alt_paper_reader') THEN
                GRANT SELECT ON public.alloc_rebalances, public.alloc_orders,
                    public.alloc_ledger, public.alloc_dividends TO alt_paper_reader;
            END IF;
        END
        $$
    """)


def downgrade() -> None:
    for t in ("alloc_dividends", "alloc_ledger", "alloc_orders", "alloc_rebalances"):
        op.drop_table(t)
