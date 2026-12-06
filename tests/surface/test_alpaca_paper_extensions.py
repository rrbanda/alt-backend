"""Tests for new alpaca_paper functions: history params, activities, account_config."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _mock_account(monkeypatch):
    account = MagicMock()
    account.method = "BROKER_READ"
    account.provider = "ALPACA"
    account.disconnected_at = None
    account.broker_account_ref = "test-broker-ref"
    return account


def _alpaca_settings(monkeypatch):
    for attr, val in [
        ("ALPACA_KEY_ID", "test-key"),
        ("ALPACA_SECRET_KEY", "test-secret"),
        ("ENVIRONMENT", "paper"),
        ("TRADING_MODE", "PAPER"),
        ("ALPACA_BASE_URL", "https://paper-api.alpaca.markets"),
        ("ALPACA_EXPECTED_ACCOUNT_NUMBER", "PA3OGNLCU"),
        ("ALPACA_HISTORY_PERIOD", "1M"),
        ("ALPACA_FILL_PAGE_SIZE", 100),
    ]:
        monkeypatch.setattr(f"app.brokers.alpaca_paper.settings.{attr}", val)


# ---------------------------------------------------------------------------
# history() with params
# ---------------------------------------------------------------------------


_MOCK_HISTORY = {
    "timestamp": [1733270400, 1733356800],
    "equity": ["98500.00", "98743.65"],
    "profit_loss": ["-500.00", "243.65"],
}


@pytest.mark.asyncio
async def test_history_default_params(monkeypatch):
    _alpaca_settings(monkeypatch)
    from app.brokers.alpaca_paper import history

    account = _mock_account(monkeypatch)
    with patch("app.brokers.alpaca_paper.verify_account", AsyncMock()), \
         patch("app.brokers.alpaca_paper.read", AsyncMock(return_value=_MOCK_HISTORY)) as mock_read:
        result = await history(account)

    mock_read.assert_called_once_with(
        "/account/portfolio/history",
        {"period": "1M", "timeframe": "1D"},
    )
    assert result["period"] == "1M"
    assert result["timeframe"] == "1D"
    assert len(result["items"]) == 2


@pytest.mark.asyncio
async def test_history_intraday_params(monkeypatch):
    _alpaca_settings(monkeypatch)
    from app.brokers.alpaca_paper import history

    account = _mock_account(monkeypatch)
    with patch("app.brokers.alpaca_paper.verify_account", AsyncMock()), \
         patch("app.brokers.alpaca_paper.read", AsyncMock(return_value=_MOCK_HISTORY)) as mock_read:
        result = await history(account, period="1W", timeframe="1H")

    mock_read.assert_called_once_with(
        "/account/portfolio/history",
        {"period": "1W", "timeframe": "1H"},
    )
    assert result["period"] == "1W"
    assert result["timeframe"] == "1H"


@pytest.mark.asyncio
async def test_history_invalid_period(monkeypatch):
    from fastapi import HTTPException
    _alpaca_settings(monkeypatch)
    from app.brokers.alpaca_paper import history

    account = _mock_account(monkeypatch)
    with patch("app.brokers.alpaca_paper.verify_account", AsyncMock()):
        with pytest.raises(HTTPException) as exc:
            await history(account, period="2Y")
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_history_invalid_timeframe(monkeypatch):
    from fastapi import HTTPException
    _alpaca_settings(monkeypatch)
    from app.brokers.alpaca_paper import history

    account = _mock_account(monkeypatch)
    with patch("app.brokers.alpaca_paper.verify_account", AsyncMock()):
        with pytest.raises(HTTPException) as exc:
            await history(account, timeframe="2D")
    assert exc.value.status_code == 400


# ---------------------------------------------------------------------------
# account_activities()
# ---------------------------------------------------------------------------


_MOCK_FILLS = [
    {
        "id": "act-001",
        "activity_type": "FILL",
        "symbol": "SPY",
        "side": "buy",
        "qty": "10",
        "price": "597.50",
        "net_amount": None,
        "transaction_time": "2026-12-04T14:30:00Z",
    }
]

_MOCK_DIV = [
    {
        "id": "div-001",
        "activity_type": "DIV",
        "symbol": "SPY",
        "side": None,
        "qty": None,
        "price": None,
        "net_amount": "12.50",
        "date": "2026-12-04",
        "description": "Cash dividend",
    }
]


@pytest.mark.asyncio
async def test_account_activities_fills(monkeypatch):
    _alpaca_settings(monkeypatch)
    from app.brokers.alpaca_paper import account_activities

    account = _mock_account(monkeypatch)
    with patch("app.brokers.alpaca_paper.verify_account", AsyncMock()), \
         patch("app.brokers.alpaca_paper.read", AsyncMock(return_value=_MOCK_FILLS)):
        result = await account_activities(account, "FILL")

    assert result["activityType"] == "FILL"
    assert len(result["items"]) == 1
    assert result["items"][0]["symbol"] == "SPY"
    assert result["items"][0]["priceUsd"] == "597.50"
    assert result["nextCursor"] is None  # only 1 item, page_size=100


@pytest.mark.asyncio
async def test_account_activities_dividends(monkeypatch):
    _alpaca_settings(monkeypatch)
    from app.brokers.alpaca_paper import account_activities

    account = _mock_account(monkeypatch)
    with patch("app.brokers.alpaca_paper.verify_account", AsyncMock()), \
         patch("app.brokers.alpaca_paper.read", AsyncMock(return_value=_MOCK_DIV)) as mock_read:
        result = await account_activities(account, "DIV")

    mock_read.assert_called_once()
    call_path = mock_read.call_args[0][0]
    assert call_path == "/account/activities/DIV"
    assert result["activityType"] == "DIV"
    assert result["items"][0]["netAmountUsd"] == "12.50"


@pytest.mark.asyncio
async def test_account_activities_invalid_type(monkeypatch):
    from fastapi import HTTPException
    _alpaca_settings(monkeypatch)
    from app.brokers.alpaca_paper import account_activities

    account = _mock_account(monkeypatch)
    with patch("app.brokers.alpaca_paper.verify_account", AsyncMock()):
        with pytest.raises(HTTPException) as exc:
            await account_activities(account, "HACK")
    assert exc.value.status_code == 400


# ---------------------------------------------------------------------------
# account_config()
# ---------------------------------------------------------------------------


_MOCK_CONFIG = {
    "dtbp_check": "both",
    "fractional_trading": True,
    "max_margin_multiplier": "4",
    "no_shorting": False,
    "pdt_check": "both",
    "trade_confirm_email": "all",
}


@pytest.mark.asyncio
async def test_account_config_happy_path(monkeypatch):
    _alpaca_settings(monkeypatch)
    from app.brokers.alpaca_paper import account_config

    account = _mock_account(monkeypatch)
    with patch("app.brokers.alpaca_paper.verify_account", AsyncMock()), \
         patch("app.brokers.alpaca_paper.read", AsyncMock(return_value=_MOCK_CONFIG)):
        result = await account_config(account)

    assert result["dtbpCheck"] == "both"
    assert result["fractionalTrading"] is True
    assert result["noShorting"] is False
    assert result["pdtCheck"] == "both"
    assert "observedAt" in result
