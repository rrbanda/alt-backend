"""Tests for new market instrument endpoints:
asset search, asset details, latest bar, corporate actions.
No network — all Alpaca calls are mocked.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _user():
    return MagicMock()


# ---------------------------------------------------------------------------
# GET /market/instruments — asset search
# ---------------------------------------------------------------------------

_MOCK_ASSET_LIST = [
    {
        "id": "b0b6dd9d-8b9b-48a9-ba46-b9d54906e415",
        "symbol": "AAPL",
        "name": "Apple Inc. Common Stock",
        "exchange": "NASDAQ",
        "class": "us_equity",
        "tradable": True,
        "fractionable": True,
        "shortable": True,
    },
    {
        "id": "8ccae427-5dd0-45b3-b5fe-7ba5e422c766",
        "symbol": "MSFT",
        "name": "Microsoft Corporation Common Stock",
        "exchange": "NASDAQ",
        "class": "us_equity",
        "tradable": True,
        "fractionable": True,
        "shortable": True,
    },
]


@pytest.mark.asyncio
async def test_search_instruments_returns_list():
    from app.routers.market import search_instruments

    with patch("app.services.alpaca_market.read", new=AsyncMock(return_value=_MOCK_ASSET_LIST)):
        with patch("app.services.alpaca_market.configured"):
            result = await search_instruments(q=None, tradable=True, asset_class="us_equity", user=_user())

    assert result["count"] == 2
    syms = [i["symbol"] for i in result["items"]]
    assert "AAPL" in syms
    assert "MSFT" in syms


@pytest.mark.asyncio
async def test_search_instruments_invalid_class_rejected():
    from fastapi import HTTPException

    from app.services.alpaca_market import asset_search

    with pytest.raises(HTTPException) as exc_info:
        with patch("app.services.alpaca_market.configured"):
            await asset_search(asset_class="INVALID")
    assert exc_info.value.status_code == 400


# ---------------------------------------------------------------------------
# GET /market/instruments/{id} — asset details
# ---------------------------------------------------------------------------

_MOCK_ASSET_DETAIL = {
    "id": "b0b6dd9d-8b9b-48a9-ba46-b9d54906e415",
    "symbol": "AAPL",
    "name": "Apple Inc. Common Stock",
    "exchange": "NASDAQ",
    "class": "us_equity",
    "status": "active",
    "tradable": True,
    "marginable": True,
    "shortable": True,
    "easy_to_borrow": True,
    "fractionable": True,
    "maintenance_margin_requirement": "30",
    "attributes": ["fractional_eh", "ipo"],
}


@pytest.mark.asyncio
async def test_get_instrument_details():
    from app.services.alpaca_market import asset_details

    with (
        patch(
            "app.services.alpaca_market.instrument",
            new=AsyncMock(return_value=("b0b6dd9d-8b9b-48a9-ba46-b9d54906e415", "AAPL")),
        ),
        patch("app.services.alpaca_market.read", new=AsyncMock(return_value=_MOCK_ASSET_DETAIL)),
    ):
        result = await asset_details("AAPL")

    assert result["symbol"] == "AAPL"
    assert result["assetId"] == "b0b6dd9d-8b9b-48a9-ba46-b9d54906e415"
    assert result["tradable"] is True
    assert result["fractionable"] is True
    assert result["shortable"] is True
    assert result["exchange"] == "NASDAQ"
    assert "fractional_eh" in result["attributes"]


# ---------------------------------------------------------------------------
# GET /market/instruments/{id}/bars/latest — latest bar
# ---------------------------------------------------------------------------

_MOCK_LATEST_BAR = {
    "symbol": "SPY",
    "bar": {
        "t": "2026-12-05T21:00:00Z",
        "o": "447.00",
        "h": "451.50",
        "l": "446.00",
        "c": "450.25",
        "v": "85000000",
        "vw": "449.80",
    },
}


@pytest.mark.asyncio
async def test_get_latest_bar_returns_ohlcv():
    from app.services.alpaca_market import latest_bar

    with (
        patch(
            "app.services.alpaca_market.instrument",
            new=AsyncMock(return_value=("asset-id-spy", "SPY")),
        ),
        patch("app.services.alpaca_market.read", new=AsyncMock(return_value=_MOCK_LATEST_BAR)),
    ):
        result = await latest_bar("SPY")

    assert result["symbol"] == "SPY"
    assert result["instrumentId"] == "asset-id-spy"
    assert result["openUsd"] == "447.00"
    assert result["closeUsd"] == "450.25"
    assert result["vwap"] is not None
    assert result["session"] == "2026-12-05"


@pytest.mark.asyncio
async def test_get_latest_bar_symbol_mismatch_fails():
    from fastapi import HTTPException

    from app.services.alpaca_market import latest_bar

    # Alpaca returns wrong symbol in response
    bad_response = {**_MOCK_LATEST_BAR, "symbol": "AAPL"}

    with (
        patch(
            "app.services.alpaca_market.instrument",
            new=AsyncMock(return_value=("asset-id-spy", "SPY")),
        ),
        patch("app.services.alpaca_market.read", new=AsyncMock(return_value=bad_response)),
    ):
        with pytest.raises(HTTPException):
            await latest_bar("SPY")


# ---------------------------------------------------------------------------
# GET /market/corporate-actions
# ---------------------------------------------------------------------------

_MOCK_CA_PAGE = {
    "corporate_actions": {
        "cash_dividends": [
            {
                "id": "ca-001",
                "symbol": "AAPL",
                "cusip": "037833100",
                "rate": "0.25",
                "ex_date": "2026-11-08",
                "record_date": "2026-11-09",
                "payable_date": "2026-11-14",
            }
        ]
    },
    "next_page_token": None,
}


@pytest.mark.asyncio
async def test_list_corporate_actions_returns_structured_data():
    from app.services.alpaca_market import corporate_actions

    reader = AsyncMock(return_value=_MOCK_CA_PAGE)
    with (
        patch("app.services.alpaca_market.configured"),
        patch("app.services.alpaca_market.read", new=reader),
    ):
        result = await corporate_actions()

    assert reader.await_args.args[0] == "/corporate-actions"
    assert reader.await_args.kwargs["version"] == "v1"
    assert result["count"] == 1
    ca = result["items"][0]
    assert ca["caId"] == "ca-001"
    assert ca["caType"] == "Dividend"
    assert ca["caSubType"] == "Cash dividend"
    assert ca["symbol"] == "AAPL"
    assert ca["cashRateUsd"] == "0.25"
    assert ca["exDate"] == "2026-11-08"


@pytest.mark.asyncio
async def test_list_corporate_actions_empty():
    from app.services.alpaca_market import corporate_actions

    with (
        patch("app.services.alpaca_market.configured"),
        patch("app.services.alpaca_market.read", new=AsyncMock(return_value={"corporate_actions": {}})),
    ):
        result = await corporate_actions()

    assert result["count"] == 0
    assert result["items"] == []


@pytest.mark.asyncio
async def test_list_corporate_actions_invalid_type_rejected():
    from fastapi import HTTPException

    from app.services.alpaca_market import corporate_actions

    with pytest.raises(HTTPException) as exc_info:
        await corporate_actions(ca_types=["NotAType"])
    assert exc_info.value.status_code == 400
