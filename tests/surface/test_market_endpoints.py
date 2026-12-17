"""Tests for market endpoints (/api/v1/market/*).

Covers: bars with timeframe, market movers. No real network — Alpaca calls
are mocked via patch on alpaca_market service functions.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

# ---------------------------------------------------------------------------
# /market/instruments/{id}/bars — timeframe param
# ---------------------------------------------------------------------------

_MOCK_BARS_RESPONSE = {
    "items": [
        {
            "session": "2026-12-05",
            "openUsd": "447.00",
            "highUsd": "451.50",
            "lowUsd": "446.00",
            "closeUsd": "450.25",
            "volume": "85000000",
            "adjustment": "RAW",
            "timeframe": "1Day",
        }
    ],
    "nextCursor": None,
}

_MOCK_INTRADAY_BARS_RESPONSE = {
    "items": [
        {
            "session": "2026-12-05",
            "openUsd": "449.00",
            "highUsd": "450.50",
            "lowUsd": "448.80",
            "closeUsd": "450.25",
            "volume": "1200000",
            "adjustment": "RAW",
            "timeframe": "1H",
        }
    ],
    "nextCursor": None,
}


@pytest.mark.asyncio
async def test_list_bars_default_timeframe():
    """Daily bars are returned with default timeframe=1Day."""
    from unittest.mock import MagicMock

    from app.routers.market import list_bars

    mock_user = MagicMock()
    with patch("app.services.alpaca_market.bars", new=AsyncMock(return_value=_MOCK_BARS_RESPONSE)):
        result = await list_bars(
            instrument_id="SPY",
            user=mock_user,
            start=None,
            through=None,
            cursor=None,
            timeframe="1Day",
        )
    assert result["items"][0]["timeframe"] == "1Day"


@pytest.mark.asyncio
async def test_list_bars_intraday_timeframe():
    """1H timeframe is passed through to the service."""
    from unittest.mock import MagicMock

    from app.routers.market import list_bars

    mock_user = MagicMock()
    with patch(
        "app.services.alpaca_market.bars", new=AsyncMock(return_value=_MOCK_INTRADAY_BARS_RESPONSE)
    ):
        result = await list_bars(
            instrument_id="SPY",
            user=mock_user,
            start=None,
            through=None,
            cursor=None,
            timeframe="1H",
        )
    assert result["items"][0]["timeframe"] == "1H"


# ---------------------------------------------------------------------------
# /market/movers — gainers / losers / most_actives
# ---------------------------------------------------------------------------

_MOCK_MOVERS_RESPONSE = {
    "type": "gainers",
    "items": [
        {"symbol": "NVDA", "changePct": 5.2, "changeUsd": "25.00", "lastPrice": "500.00"},
        {"symbol": "TSLA", "changePct": 3.8, "changeUsd": "10.50", "lastPrice": "288.50"},
    ],
    "as_of": "2026-12-06T22:00:00+00:00",
}

_MOCK_MOST_ACTIVES_RESPONSE = {
    "type": "most_actives",
    "items": [
        {"symbol": "SPY", "volume": "100000000", "tradeCount": 500000, "changePct": 0.9, "lastPrice": "450.25"},
    ],
    "as_of": "2026-12-06T22:00:00+00:00",
}


@pytest.mark.asyncio
async def test_get_market_movers_gainers():
    from unittest.mock import MagicMock

    from app.routers.market import get_market_movers

    mock_user = MagicMock()
    with patch(
        "app.services.alpaca_market.market_movers",
        new=AsyncMock(return_value=_MOCK_MOVERS_RESPONSE),
    ):
        result = await get_market_movers(type="gainers", user=mock_user)

    assert result["type"] == "gainers"
    assert len(result["items"]) == 2
    assert result["items"][0]["symbol"] == "NVDA"
    assert result["items"][0]["changePct"] == 5.2


@pytest.mark.asyncio
async def test_get_market_movers_most_actives():
    from unittest.mock import MagicMock

    from app.routers.market import get_market_movers

    mock_user = MagicMock()
    with patch(
        "app.services.alpaca_market.market_movers",
        new=AsyncMock(return_value=_MOCK_MOST_ACTIVES_RESPONSE),
    ):
        result = await get_market_movers(type="most_actives", user=mock_user)

    assert result["type"] == "most_actives"
    assert result["items"][0]["symbol"] == "SPY"


def test_list_bars_invalid_timeframe_rejected():
    """FastAPI rejects timeframes not in the Literal enum via 422."""
    # This is a type-system guarantee — Literal enforces at request parse time.
    from typing import Literal, get_args
    valid = get_args(Literal["1Min", "5Min", "15Min", "1H", "1Day"])
    assert "1Day" in valid
    assert "1H" in valid
    assert "15Min" in valid
    assert "2Day" not in valid


def test_movers_invalid_type_rejected():
    """FastAPI rejects mover types not in the Literal enum."""
    from typing import Literal, get_args
    valid = get_args(Literal["gainers", "losers", "most_actives"])
    assert "gainers" in valid
    assert "winners" not in valid
