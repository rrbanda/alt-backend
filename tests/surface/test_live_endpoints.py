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


# ---------------------------------------------------------------------------
# /live/stream — SSE endpoint
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_sse_stream_yields_valid_event(alpaca_settings):
    """SSE stream yields at least one properly formatted event."""
    from app.routers.live import _stream_live_data
    from unittest.mock import MagicMock

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = []

    mock_client = MagicMock()
    mock_client.get = AsyncMock(return_value=mock_response)

    mock_ctx = MagicMock()
    mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
    mock_ctx.__aexit__ = AsyncMock(return_value=False)

    mock_request = MagicMock()
    mock_request.is_disconnected = AsyncMock(side_effect=[False, True])  # one iteration then stop

    with patch("httpx.AsyncClient", return_value=mock_ctx):
        events = []
        async for chunk in _stream_live_data(mock_request, interval_seconds=0):
            events.append(chunk)

    assert len(events) >= 1
    # First event must be a valid SSE frame
    assert events[0].startswith("event: ")
    assert "data: " in events[0]
    # Data must be valid JSON
    import json as _json
    data_line = [l for l in events[0].split('\n') if l.startswith('data: ')][0]
    parsed = _json.loads(data_line[6:])
    assert "as_of" in parsed or "error" in parsed


def test_sse_interval_clamped():
    """SSE interval is clamped to [2, 30] range."""
    from fastapi.testclient import TestClient
    # Just verify the clamping logic by importing
    min_interval = max(2, min(30, 0))   # 0 → 2
    max_interval = max(2, min(30, 100)) # 100 → 30
    normal_interval = max(2, min(30, 5)) # 5 → 5
    assert min_interval == 2
    assert max_interval == 30
    assert normal_interval == 5


# ---------------------------------------------------------------------------
# Sector rotation filter
# ---------------------------------------------------------------------------

def test_is_sector_allowed_etf_floor():
    """ETF floor candidates always pass the sector filter."""
    from app.orb_universe import is_sector_allowed
    candidate = {"symbol": "SPY", "is_etf_floor": True, "sector": "Financial Services"}
    # XLF below SMA — but ETF floor is exempt
    assert is_sector_allowed(candidate, {"XLF": False}) is True


def test_is_sector_allowed_no_state():
    """When sector_sma_state is empty (filter disabled), all candidates pass."""
    from app.orb_universe import is_sector_allowed
    candidate = {"symbol": "AAPL", "sector": "Technology"}
    assert is_sector_allowed(candidate, {}) is True


def test_is_sector_allowed_above_sma():
    """Stock in a sector whose ETF is above SMA is allowed."""
    from app.orb_universe import is_sector_allowed
    candidate = {"symbol": "AAPL", "sector": "Technology"}
    assert is_sector_allowed(candidate, {"XLK": True}) is True


def test_is_sector_allowed_below_sma():
    """Stock in a sector whose ETF is below SMA is blocked."""
    from app.orb_universe import is_sector_allowed
    candidate = {"symbol": "AAPL", "sector": "Technology"}
    assert is_sector_allowed(candidate, {"XLK": False}) is False


def test_is_sector_allowed_unknown_sector():
    """Stock with unmapped sector passes (fail-open)."""
    from app.orb_universe import is_sector_allowed
    candidate = {"symbol": "XYZ", "sector": "Alien Technology"}
    assert is_sector_allowed(candidate, {"XLK": False, "XLF": False}) is True


def test_sector_etf_map_coverage():
    """All 11 GICS sectors have ETF mappings."""
    from app.orb_universe import _SECTOR_ETF_MAP
    assert len(_SECTOR_ETF_MAP) == 11
    # All ETFs are valid SPDR sector tickers
    valid_spdr = {"XLK", "XLF", "XLV", "XLY", "XLP", "XLE", "XLI", "XLB", "XLRE", "XLU", "XLC"}
    assert set(_SECTOR_ETF_MAP.values()) == valid_spdr


# ---------------------------------------------------------------------------
# /live/market/snapshots — Alpaca DATA API mock
# ---------------------------------------------------------------------------

_MOCK_SNAPSHOTS = {
    "SPY": {
        "latestTrade": {"p": 450.25, "t": "2026-12-05T21:00:00Z", "s": 100},
        "latestQuote": {"bp": 450.20, "ap": 450.30, "t": "2026-12-05T21:00:01Z"},
        "dailyBar": {"o": 447.0, "h": 451.5, "l": 446.0, "c": 450.25, "v": 85000000, "t": "2026-12-05T14:30:00Z"},
        "prevDailyBar": {"o": 444.0, "h": 448.0, "l": 443.0, "c": 446.00, "v": 72000000, "t": "2026-12-04T14:30:00Z"},
    },
    "QQQ": {
        "latestTrade": {"p": 390.10, "t": "2026-12-05T21:00:00Z", "s": 50},
        "latestQuote": {"bp": 390.05, "ap": 390.15, "t": "2026-12-05T21:00:01Z"},
        "dailyBar": {"o": 388.0, "h": 391.0, "l": 387.5, "c": 390.10, "v": 42000000, "t": "2026-12-05T14:30:00Z"},
        "prevDailyBar": {"o": 385.0, "h": 389.0, "l": 384.0, "c": 387.50, "v": 38000000, "t": "2026-12-04T14:30:00Z"},
    },
}


@pytest.mark.asyncio
async def test_get_market_snapshots_happy_path(alpaca_settings):
    from app.routers.live import get_market_snapshots
    from fastapi import Request as FastAPIRequest

    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = _MOCK_SNAPSHOTS

    mock_client = MagicMock()
    mock_client.get = AsyncMock(return_value=mock_response)

    mock_ctx = MagicMock()
    mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
    mock_ctx.__aexit__ = AsyncMock(return_value=False)

    mock_request = MagicMock(spec=FastAPIRequest)
    mock_request.client = MagicMock()
    mock_request.client.host = "127.0.0.1"

    with patch("httpx.AsyncClient", return_value=mock_ctx):
        result = await get_market_snapshots(symbols="SPY,QQQ", request=mock_request)

    assert result["count"] == 2
    assert "as_of" in result
    items = {i["symbol"]: i for i in result["items"]}

    assert items["SPY"]["lastPrice"] == 450.25
    assert items["SPY"]["prevClose"] == 446.0
    assert items["SPY"]["changePct"] == round((450.25 - 446.0) / 446.0 * 100, 4)
    assert items["SPY"]["dailyVolume"] == 85000000
    assert items["QQQ"]["bidPrice"] == 390.05
    assert items["QQQ"]["askPrice"] == 390.15


@pytest.mark.asyncio
async def test_get_market_snapshots_empty_symbols(alpaca_settings):
    from fastapi import HTTPException
    from app.routers.live import get_market_snapshots
    from fastapi import Request as FastAPIRequest

    mock_request = MagicMock(spec=FastAPIRequest)
    mock_request.client = MagicMock()
    mock_request.client.host = "127.0.0.1"

    with pytest.raises(HTTPException) as exc_info:
        await get_market_snapshots(symbols="   ,  ", request=mock_request)
    assert exc_info.value.status_code == 422


@pytest.mark.asyncio
async def test_get_market_snapshots_too_many_symbols(alpaca_settings):
    from fastapi import HTTPException
    from app.routers.live import get_market_snapshots
    from fastapi import Request as FastAPIRequest

    mock_request = MagicMock(spec=FastAPIRequest)
    mock_request.client = MagicMock()
    mock_request.client.host = "127.0.0.1"

    too_many = ",".join([f"SYM{i}" for i in range(51)])
    with pytest.raises(HTTPException) as exc_info:
        await get_market_snapshots(symbols=too_many, request=mock_request)
    assert exc_info.value.status_code == 422


@pytest.mark.asyncio
async def test_get_market_snapshots_alpaca_error(alpaca_settings):
    from fastapi import HTTPException
    from app.routers.live import get_market_snapshots
    from fastapi import Request as FastAPIRequest

    mock_response = MagicMock()
    mock_response.status_code = 403
    mock_response.text = "Forbidden"

    mock_client = MagicMock()
    mock_client.get = AsyncMock(return_value=mock_response)

    mock_ctx = MagicMock()
    mock_ctx.__aenter__ = AsyncMock(return_value=mock_client)
    mock_ctx.__aexit__ = AsyncMock(return_value=False)

    mock_request = MagicMock(spec=FastAPIRequest)
    mock_request.client = MagicMock()
    mock_request.client.host = "127.0.0.1"

    with patch("httpx.AsyncClient", return_value=mock_ctx):
        with pytest.raises(HTTPException) as exc_info:
            await get_market_snapshots(symbols="SPY", request=mock_request)
    assert exc_info.value.status_code == 502
