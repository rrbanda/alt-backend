"""Integration tests for the trading on/off API and status endpoint."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text

from app.auth import User, require_auth
from app.database import get_db
from app.models.gate import TradingApproval
from app.routers import trading_controls


@pytest.fixture
def app(engine) -> FastAPI:
    from sqlalchemy.ext.asyncio import async_sessionmaker

    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)

    async def _get_db():
        async with factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    _app = FastAPI()
    _app.include_router(trading_controls.router, prefix="/api/v1")
    _app.dependency_overrides[require_auth] = lambda: User("owner", None, "paper:test-controls")
    _app.dependency_overrides[get_db] = _get_db
    return _app


@pytest.fixture
async def client(app: FastAPI) -> AsyncClient:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def test_status_returns_defaults_with_no_data(client: AsyncClient):
    """With no grant, no marks, no alerts: returns safe defaults."""
    r = await client.get("/api/v1/controls/trading")
    assert r.status_code == 200
    body = r.json()
    assert body["grantActive"] is False
    assert body["tradingApproved"] is True   # no row = approved by default
    assert body["trading"] is False           # false because grant inactive
    assert body["unresolvedCriticalAlerts"] == 0
    assert body["openPositions"] == 0
    assert "observedAt" in body
    assert "config" in body


async def test_disable_then_enable_trading(client: AsyncClient):
    """Disable blocks new entries; enable restores them."""
    # Initially approved by default
    r = await client.get("/api/v1/controls/trading")
    assert r.json()["tradingApproved"] is True

    # Disable
    r = await client.post("/api/v1/controls/trading/disable")
    assert r.status_code == 200
    assert r.json()["tradingApproved"] is False

    # Status reflects the change
    r = await client.get("/api/v1/controls/trading")
    assert r.json()["tradingApproved"] is False

    # Enable
    r = await client.post("/api/v1/controls/trading/enable")
    assert r.status_code == 200
    assert r.json()["tradingApproved"] is True

    # Status reflects restoration
    r = await client.get("/api/v1/controls/trading")
    assert r.json()["tradingApproved"] is True


async def test_enable_disable_idempotent(client: AsyncClient):
    """Repeated enable/disable is safe (upsert, no duplicate rows)."""
    for _ in range(3):
        r = await client.post("/api/v1/controls/trading/disable")
        assert r.json()["tradingApproved"] is False

    for _ in range(3):
        r = await client.post("/api/v1/controls/trading/enable")
        assert r.json()["tradingApproved"] is True


async def test_disable_persists_in_db(client: AsyncClient, db):
    """Disable writes a row to trading_approval table."""
    scope = "paper:test-controls"
    # No row before disable
    row = await db.scalar(select(TradingApproval).where(TradingApproval.scope == scope))
    assert row is None

    await client.post("/api/v1/controls/trading/disable")

    # Row now exists — raw scalar returns the approved bool directly
    approved = await db.scalar(
        text("select approved from trading_approval where scope=:s"),
        {"s": scope},
    )
    assert approved is False
