"""Tests for live dashboard endpoints (/api/v1/live/*).

Uses httpx MockTransport to fake Alpaca responses and AsyncMock for DB
so no real network or database is needed.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from app.routers.live import _now_et, _phase_and_next, router


# ---------------------------------------------------------------------------
# Phase logic tests — pure function, no I/O
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "hour,minute,positions,expected_phase,expected_next",
    [
        (8, 0, 0, "pre_market", "market_open"),
        (9, 29, 0, "pre_market", "market_open"),
        (9, 30, 0, "or_collection", "or_complete"),
        (9, 55, 0, "or_collection", "or_complete"),
        (10, 0, 0, "awaiting_breakout", "eod_liquidation"),
        (11, 30, 0, "awaiting_breakout", "eod_liquidation"),
        (11, 30, 3, "monitoring", "eod_liquidation"),
        (15, 44, 2, "monitoring", "eod_liquidation"),
        (15, 45, 0, "eod_liquidation", "market_close"),
        (15, 59, 1, "eod_liquidation", "market_close"),
        (16, 0, 0, "session_closed", "next_session_open"),
        (17, 0, 0, "session_closed", "next_session_open"),
    ],
)
def test_phase_and_next(hour, minute, positions, expected_phase, expected_next):
    now_et = datetime.now(timezone.utc).replace(hour=hour, minute=minute, second=0)
    phase, next_event, secs = _phase_and_next(now_et, positions)
    assert phase == expected_phase, f"Expected {expected_phase!r}, got {phase!r} at {hour}:{minute:02d}"
    assert next_event == expected_next
    assert secs >= 0


def test_phase_monitoring_requires_positions():
    now_et = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0)
    phase_no_pos, _, _ = _phase_and_next(now_et, 0)
    phase_with_pos, _, _ = _phase_and_next(now_et, 1)
    assert phase_no_pos == "awaiting_breakout"
    assert phase_with_pos == "monitoring"


def test_phase_eod_countdown_decreases():
    """Seconds to eod_liquidation decreases as time approaches 15:45."""
    # Use fixed datetimes — not now() — so the test is not time-of-day dependent.
    base = datetime(2026, 12, 4, 10, 0, 0, tzinfo=timezone.utc)
    now_early = base.replace(hour=11, minute=0)
    now_late = base.replace(hour=14, minute=0)
    _, _, secs_early = _phase_and_next(now_early, 1)
    _, _, secs_late = _phase_and_next(now_late, 1)
    assert secs_early > secs_late


# ---------------------------------------------------------------------------
# /live/account — Alpaca mock
# ---------------------------------------------------------------------------

_MOCK_ACCOUNT = {
    "equity": "99321.12",
    "cash": "61103.28",
    "buying_power": "351937.01",
    "portfolio_value": "99321.12",
    "last_equity": "100000.00",
    "daytrade_count": "0",
    "pattern_day_trader": False,
    "account_number": "PA3OGNLCU",
    "status": "ACTIVE",
}


def _make_mock_transport(responses: dict[str, Any]):
    """Return an httpx MockTransport that returns pre-canned JSON responses."""
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        for pattern, body in responses.items():
            if pattern in path:
                return httpx.Response(200, json=body)
        return httpx.Response(404, json={"message": "not found"})
    return httpx.MockTransport(handler)


@pytest.fixture()
def alpaca_settings(monkeypatch):
    monkeypatch.setattr("app.routers.live.settings.ALPACA_KEY_ID", "test-key")
    monkeypatch.setattr("app.routers.live.settings.ALPACA_SECRET_KEY", "test-secret")
    monkeypatch.setattr(
        "app.routers.live.settings.ALPACA_BASE_URL",
        "https://paper-api.alpaca.markets",
    )
    monkeypatch.setattr("app.routers.live.settings.AGENT_API_KEY", "test-agent-key")


@pytest.mark.asyncio
async def test_get_live_account_happy_path(alpaca_settings):
    from app.routers.live import get_live_account

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = _MOCK_ACCOUNT

    mock_client = MagicMock()
    mock_client.get = AsyncMock(return_value=mock_response)

    mock_ctx = MagicMock()
    mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
    mock_ctx.__aexit__ = AsyncMock(return_value=False)

    with patch("httpx.AsyncClient", return_value=mock_ctx):
        result = await get_live_account()

    assert result["equity"] == 99321.12
    assert result["cash"] == 61103.28
    assert result["day_pnl"] == round(99321.12 - 100000.0, 2)
    assert result["account_number"] == "PA3OGNLCU"
    assert "as_of" in result


@pytest.mark.asyncio
async def test_get_live_account_alpaca_error(alpaca_settings):
    from fastapi import HTTPException
    from app.routers.live import get_live_account

    mock_response = MagicMock()
    mock_response.status_code = 401
    mock_response.text = "unauthorized"

    mock_client = MagicMock()
    mock_client.get = AsyncMock(return_value=mock_response)

    mock_ctx = MagicMock()
    mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
    mock_ctx.__aexit__ = AsyncMock(return_value=False)

    with patch("httpx.AsyncClient", return_value=mock_ctx):
        with pytest.raises(HTTPException) as exc_info:
            await get_live_account()
    assert exc_info.value.status_code == 502


# ---------------------------------------------------------------------------
# /live/positions — Alpaca + DB mock
# ---------------------------------------------------------------------------

_MOCK_POSITIONS = [
    {
        "symbol": "SPY",
        "qty": "13",
        "side": "long",
        "avg_entry_price": "738.772308",
        "current_price": "740.025",
        "unrealized_pl": "16.28",
        "unrealized_plpc": "0.00022",
        "market_value": "9620.33",
        "cost_basis": "9604.04",
    },
    {
        "symbol": "AMZN",
        "qty": "74",
        "side": "long",
        "avg_entry_price": "268.28",
        "current_price": "258.78",
        "unrealized_pl": "-703.00",
        "unrealized_plpc": "-0.0356",
        "market_value": "19149.72",
        "cost_basis": "19852.72",
    },
]

_MOCK_ORB_ROWS = [
    {
        "symbol": "SPY",
        "state": "PROTECTED",
        "actual_stop_price": Decimal("733.00"),
        "stop_order_id": "stop-abc",
        "session_date": date(2026, 12, 3),
    }
]


@pytest.mark.asyncio
async def test_get_live_positions_enriches_with_orb_context(alpaca_settings):
    from app.routers.live import get_live_positions

    # Build a fully async-compatible DB mock
    mock_db = AsyncMock()
    mock_result = MagicMock()
    mock_result.mappings.return_value.all.return_value = _MOCK_ORB_ROWS
    mock_db.execute = AsyncMock(return_value=mock_result)

    mock_ctx = MagicMock()
    mock_ctx.__aenter__ = AsyncMock(return_value=mock_db)
    mock_ctx.__aexit__ = AsyncMock(return_value=False)

    # httpx responses are synchronous objects — MagicMock, not AsyncMock
    mock_http_response = MagicMock()
    mock_http_response.status_code = 200
    mock_http_response.json.return_value = _MOCK_POSITIONS

    mock_http_client = MagicMock()
    mock_http_client.get = AsyncMock(return_value=mock_http_response)

    mock_http_ctx = MagicMock()
    mock_http_ctx.__aenter__ = AsyncMock(return_value=mock_http_client)
    mock_http_ctx.__aexit__ = AsyncMock(return_value=False)

    with (
        patch("app.routers.live.async_session_factory", return_value=mock_ctx),
        patch("httpx.AsyncClient", return_value=mock_http_ctx),
    ):
        result = await get_live_positions()

    positions = {p["symbol"]: p for p in result["positions"]}

    # SPY should have ORB context
    assert positions["SPY"]["orb_state"] == "PROTECTED"
    assert positions["SPY"]["stop_price"] == 733.0
    assert positions["SPY"]["is_orb_position"] is True
    assert positions["SPY"]["risk_to_stop"] is not None

    # AMZN has no ORB context (orphan)
    assert positions["AMZN"]["orb_state"] is None
    assert positions["AMZN"]["is_orb_position"] is False
    assert positions["AMZN"]["stop_price"] is None

    assert result["count"] == 2
    assert "total_unrealized_pnl" in result
    assert "as_of" in result


@pytest.mark.asyncio
async def test_get_live_positions_empty(alpaca_settings):
    from app.routers.live import get_live_positions

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = []

    mock_client = MagicMock()
    mock_client.get = AsyncMock(return_value=mock_response)

    mock_ctx = MagicMock()
    mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
    mock_ctx.__aexit__ = AsyncMock(return_value=False)

    with patch("httpx.AsyncClient", return_value=mock_ctx):
        result = await get_live_positions()

    assert result["positions"] == []
    assert result["count"] == 0
    assert result["total_unrealized_pnl"] == 0.0


# ---------------------------------------------------------------------------
# /live/worker-status — DB mock
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_worker_status_monitoring_phase(alpaca_settings):
    from app.routers.live import get_worker_status

    # Build DB mock — two sequential execute() calls (session, counts)
    sess_row = {"id": "abc123", "session": date(2026, 12, 3), "candidate_count": 7}
    cnt_row = {"open_cnt": 3, "total_cnt": 3}

    sess_result = MagicMock()
    sess_result.mappings.return_value.first.return_value = sess_row

    cnt_result = MagicMock()
    cnt_result.mappings.return_value.first.return_value = cnt_row

    mock_db = AsyncMock()
    mock_db.execute = AsyncMock(side_effect=[sess_result, cnt_result])

    mock_ctx = MagicMock()
    mock_ctx.__aenter__ = AsyncMock(return_value=mock_db)
    mock_ctx.__aexit__ = AsyncMock(return_value=False)

    # Simulate 11:30 AM ET — monitoring phase
    fixed_et = datetime(2026, 12, 3, 11, 30, 0, tzinfo=timezone.utc)

    with (
        patch("app.routers.live.async_session_factory", return_value=mock_ctx),
        patch("app.routers.live._now_et", return_value=fixed_et),
        patch("app.routers.live.date") as mock_date_cls,
    ):
        mock_date_cls.today.return_value = date(2026, 12, 3)
        result = await get_worker_status()

    assert result["session_id"] == "abc123"
    assert result["candidate_count"] == 7
    assert result["positions_open"] == 3
    assert result["market_open"] is True
    assert result["phase"] == "monitoring"
    assert result["next_event"] == "eod_liquidation"
    assert result["next_event_in_seconds"] > 0
    assert "as_of" in result
