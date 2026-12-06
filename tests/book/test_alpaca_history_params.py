"""Tests for extended alpaca_paper broker functions:
history() with period/timeframe params, account_activities(), account_config().

All tests mock the underlying read() call — no network or DB needed.
"""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# Shared account fixture
# ---------------------------------------------------------------------------


def _make_account(ref="alpaca-ref-uuid"):
    a = MagicMock()
    a.method = "BROKER_READ"
    a.provider = "ALPACA"
    a.disconnected_at = None
    a.broker_account_ref = ref
    return a


# ---------------------------------------------------------------------------
# history() — period + timeframe params
# ---------------------------------------------------------------------------

_MOCK_HISTORY = {
    "timestamp": [1733356800, 1733443200, 1733529600],
    "equity": ["98500.00", "98743.65", None],
    "base_value": "98000.00",
}


@pytest.mark.asyncio
async def test_history_default_params():
    """history() defaults to timeframe=1D and config period."""
    from app.brokers.alpaca_paper import history

    account = _make_account()
    with (
        patch("app.brokers.alpaca_paper.verify_account", new=AsyncMock()),
        patch("app.brokers.alpaca_paper.read", new=AsyncMock(return_value=_MOCK_HISTORY)) as mock_read,
    ):
        result = await history(account)

    call_params = mock_read.call_args[0][1]
    assert call_params["timeframe"] == "1D"
    assert result["timeframe"] == "1D"
    assert result["period"] in {"1M", "3M", "6M", "1A"}  # from settings
    assert len(result["items"]) == 3
    # None equity maps to equityUsd=None
    assert result["items"][2]["equityUsd"] is None


@pytest.mark.asyncio
async def test_history_intraday_timeframe():
    """history() forwards 1H timeframe to Alpaca."""
    from app.brokers.alpaca_paper import history

    account = _make_account()
    with (
        patch("app.brokers.alpaca_paper.verify_account", new=AsyncMock()),
        patch("app.brokers.alpaca_paper.read", new=AsyncMock(return_value=_MOCK_HISTORY)) as mock_read,
    ):
        result = await history(account, period="1W", timeframe="1H")

    call_params = mock_read.call_args[0][1]
    assert call_params["timeframe"] == "1H"
    assert call_params["period"] == "1W"
    assert result["timeframe"] == "1H"
    assert result["period"] == "1W"


@pytest.mark.asyncio
async def test_history_invalid_period_rejected():
    """Invalid period raises HTTPException 400."""
    from fastapi import HTTPException
    from app.brokers.alpaca_paper import history

    account = _make_account()
    with (
        patch("app.brokers.alpaca_paper.verify_account", new=AsyncMock()),
        patch("app.brokers.alpaca_paper.read", new=AsyncMock()),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await history(account, period="2M")
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_history_invalid_timeframe_rejected():
    """Invalid timeframe raises HTTPException 400."""
    from fastapi import HTTPException
    from app.brokers.alpaca_paper import history

    account = _make_account()
    with (
        patch("app.brokers.alpaca_paper.verify_account", new=AsyncMock()),
        patch("app.brokers.alpaca_paper.read", new=AsyncMock()),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await history(account, timeframe="1Day")  # valid for market service, not broker
    assert exc_info.value.status_code == 400


# ---------------------------------------------------------------------------
# account_activities() — dividends and fills
# ---------------------------------------------------------------------------

_MOCK_FILL_ACTIVITIES = [
    {
        "id": "act1",
        "activity_type": "FILL",
        "symbol": "SPY",
        "side": "buy",
        "qty": "13",
        "price": "450.25",
        "net_amount": None,
        "description": None,
        "per_share_amount": None,
        "transaction_time": "2026-12-05T14:35:00+00:00",
        "order_id": "ord-abc",
    }
]

_MOCK_DIV_ACTIVITIES = [
    {
        "id": "div1",
        "activity_type": "DIV",
        "symbol": "SPY",
        "side": None,
        "qty": None,
        "price": None,
        "net_amount": "12.50",
        "per_share_amount": "0.1700",
        "description": "Cash dividend",
        "date": "2026-12-05",
        "transaction_time": None,
    }
]


@pytest.mark.asyncio
async def test_account_activities_fills():
    """FILL activities are structured with symbol, side, quantity, price."""
    from app.brokers.alpaca_paper import account_activities

    account = _make_account()
    with (
        patch("app.brokers.alpaca_paper.verify_account", new=AsyncMock()),
        patch("app.brokers.alpaca_paper.read", new=AsyncMock(return_value=_MOCK_FILL_ACTIVITIES)) as mock_read,
    ):
        result = await account_activities(account, activity_type="FILL")

    assert result["activityType"] == "FILL"
    assert len(result["items"]) == 1
    item = result["items"][0]
    assert item["activityId"] == "act1"
    assert item["symbol"] == "SPY"
    assert item["side"] == "buy"
    assert item["quantity"] is not None
    assert item["priceUsd"] is not None


@pytest.mark.asyncio
async def test_account_activities_dividends():
    """DIV activities include netAmountUsd and correct activity type."""
    from app.brokers.alpaca_paper import account_activities

    account = _make_account()
    with (
        patch("app.brokers.alpaca_paper.verify_account", new=AsyncMock()),
        patch("app.brokers.alpaca_paper.read", new=AsyncMock(return_value=_MOCK_DIV_ACTIVITIES)),
    ):
        result = await account_activities(account, activity_type="DIV")

    assert result["activityType"] == "DIV"
    item = result["items"][0]
    assert item["activityId"] == "div1"
    assert item["activityType"] == "DIV"
    assert item["netAmountUsd"] is not None
    assert item["symbol"] == "SPY"


@pytest.mark.asyncio
async def test_account_activities_invalid_type():
    """Unknown activity type raises HTTPException 400."""
    from fastapi import HTTPException
    from app.brokers.alpaca_paper import account_activities

    account = _make_account()
    with (
        patch("app.brokers.alpaca_paper.verify_account", new=AsyncMock()),
        patch("app.brokers.alpaca_paper.read", new=AsyncMock()),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await account_activities(account, activity_type="INVALID")
    assert exc_info.value.status_code == 400


# ---------------------------------------------------------------------------
# account_config()
# ---------------------------------------------------------------------------

_MOCK_CONFIG = {
    "dtbp_check": "both",
    "fractional_trading": True,
    "max_margin_multiplier": "4",
    "no_shorting": False,
    "pdt_check": "entry",
    "suspend_trade": False,
    "trade_confirm_email": "all",
}


@pytest.mark.asyncio
async def test_account_config_returns_structured_data():
    """account_config() fetches /account/configurations and returns camelCase fields."""
    from app.brokers.alpaca_paper import account_config

    account = _make_account()
    with (
        patch("app.brokers.alpaca_paper.verify_account", new=AsyncMock()),
        patch("app.brokers.alpaca_paper.read", new=AsyncMock(return_value=_MOCK_CONFIG)) as mock_read,
    ):
        result = await account_config(account)

    mock_read.assert_called_once_with("/account/configurations")
    assert result["dtbpCheck"] == "both"
    assert result["fractionalTrading"] is True
    assert result["noShorting"] is False
    assert result["pdtCheck"] == "entry"
    assert "observedAt" in result


@pytest.mark.asyncio
async def test_account_config_alpaca_non_dict_fails():
    """Non-dict response from Alpaca raises HTTPException 503."""
    from fastapi import HTTPException
    from app.brokers.alpaca_paper import account_config

    account = _make_account()
    with (
        patch("app.brokers.alpaca_paper.verify_account", new=AsyncMock()),
        patch("app.brokers.alpaca_paper.read", new=AsyncMock(return_value=[])),
    ):
        with pytest.raises(HTTPException):
            await account_config(account)
