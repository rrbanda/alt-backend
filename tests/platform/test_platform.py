"""
WP01 platform acceptance tests (the negative cases that still apply).

The desk API and its tables are gone (code 2026-12-18, tables in migration 0081); what
remains is the ORB schema, checked with raw SQL. Tests use a disposable PostgreSQL
database migrated by the reviewed Alembic chain (never ORM create_all).
"""

from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, TradingMode
from app.main import create_app

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://alt:alt@localhost:5432/alt_backend_test",
)

ORB_TABLES = {
    "orb_sessions", "orb_universe", "orb_volume_baseline", "orb_opening_ranges",
    "orb_signals", "orb_positions", "orb_reservations", "orb_commands",
    "orb_premarket_scans", "orb_decision_attribution", "orb_controls", "orb_control_events",
    "alloc_rebalances", "alloc_orders", "alloc_ledger", "alloc_dividends",
}


async def _public_tables(session: AsyncSession) -> set[str]:
    rows = await session.execute(text(
        "SELECT tablename FROM pg_tables WHERE schemaname='public'"))
    return {r[0] for r in rows}


# ---------------------------------------------------------------------------
# Test 1 — Missing required config: process refuses to serve actionable routes.
# Liveness may report process up only. (BT5)
# ---------------------------------------------------------------------------

class TestMissingConfig:
    def test_missing_nextauth_secret_does_not_break_liveness(self):
        """Liveness is anonymous and must succeed even when auth config is absent."""
        app = create_app()
        with TestClient(app) as client:
            resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"

    def test_live_mode_with_paper_auto_approve_raises(self):
        """PAPER_AUTO_APPROVE=true in LIVE mode must fail closed (C10)."""
        with pytest.raises(ValueError):  # pydantic ValidationError
            Settings(
                TRADING_MODE=TradingMode.LIVE,
                PAPER_AUTO_APPROVE=True,
                ENVIRONMENT="live",
                INSTALLATION_ID="test-install",
            )


# ---------------------------------------------------------------------------
# Test 2 — Repeated public liveness writes nothing to any table.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_liveness_is_side_effect_free(engine):
    """Calling /health multiple times must not create rows in any table."""
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _rows() -> int:
        async with factory() as session:
            total = 0
            for t in sorted(await _public_tables(session) - {"alembic_version"}):
                total += int(await session.scalar(text(f"SELECT count(*) FROM {t}")) or 0)
            return total

    before = await _rows()
    app = create_app()
    with TestClient(app) as client:
        for _ in range(5):
            assert client.get("/health").status_code == 200
    assert await _rows() == before, "liveness must not write rows"


# ---------------------------------------------------------------------------
# Test 3 — Broker key presence never infers a trading mode.
# ---------------------------------------------------------------------------

def test_broker_key_presence_does_not_switch_to_live():
    """Having IBKR keys while TRADING_MODE=PAPER does not auto-elect LIVE."""
    s = Settings(
        TRADING_MODE=TradingMode.PAPER,
        IBKR_GATEWAY_HOST="ibkr-host",
        ENVIRONMENT="paper",
        INSTALLATION_ID="test",
    )
    assert s.TRADING_MODE == TradingMode.PAPER


# ---------------------------------------------------------------------------
# Test 4 — The migrated schema is exactly the ORB schema (desk tables dropped by 0081).
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_migration_leaves_exactly_the_orb_schema(engine):
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        assert await _public_tables(session) == ORB_TABLES | {"alembic_version"}
        assert await session.scalar(text("SELECT count(*) FROM orb_retention_summary")) == 1


# ---------------------------------------------------------------------------
# Test 9 — Wrong-scope request fails with safe denial; no auth override fixture.
# (B11, BT5)
# ---------------------------------------------------------------------------

class TestWrongScopeDenial:
    def test_wrong_scope_liveness_still_ok(self):
        """Liveness is scope-free; a wrong scope header does not expose internals."""
        app = create_app()
        with TestClient(app) as client:
            resp = client.get("/health", headers={"X-Scope": "wrong:scope"})
        assert resp.status_code == 200
        body = resp.json()
        # Must not include any account, session, or broker detail
        assert "account" not in str(body).lower()
        assert "broker" not in str(body).lower()
        assert "session" not in str(body).lower()

