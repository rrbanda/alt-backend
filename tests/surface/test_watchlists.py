"""Tests for watchlist broker functions and market router endpoints.
No network — Alpaca calls are mocked.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# Shared Alpaca response shapes
# ---------------------------------------------------------------------------

_WL_ITEM = {
    "id": "wl-abc123",
    "name": "My Watchlist",
    "created_at": "2026-12-01T00:00:00Z",
    "updated_at": "2026-12-05T10:00:00Z",
    "assets": [
        {"symbol": "SPY"},
        {"symbol": "AAPL"},
    ],
}

_WL_LIST = [
    {"id": "wl-abc123", "name": "My Watchlist", "created_at": "2026-12-01T00:00:00Z",
     "updated_at": "2026-12-05T10:00:00Z", "assets": [{"symbol": "SPY"}]},
    {"id": "wl-def456", "name": "Tech Picks", "created_at": "2026-12-02T00:00:00Z",
     "updated_at": "2026-12-04T10:00:00Z", "assets": []},
]


# ---------------------------------------------------------------------------
# watchlists_list()
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_watchlists_list_returns_all():
    from app.brokers.alpaca_paper import watchlists_list

    with (
        patch("app.brokers.alpaca_paper.configured"),
        patch("app.brokers.alpaca_paper.read", new=AsyncMock(return_value=_WL_LIST)),
    ):
        result = await watchlists_list()

    assert len(result["items"]) == 2
    ids = [w["watchlistId"] for w in result["items"]]
    assert "wl-abc123" in ids
    assert "wl-def456" in ids


# ---------------------------------------------------------------------------
# watchlist_get()
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_watchlist_get_returns_symbols():
    from app.brokers.alpaca_paper import watchlist_get

    with (
        patch("app.brokers.alpaca_paper.configured"),
        patch("app.brokers.alpaca_paper.read", new=AsyncMock(return_value=_WL_ITEM)),
    ):
        result = await watchlist_get("wl-abc123")

    assert result["watchlistId"] == "wl-abc123"
    assert result["name"] == "My Watchlist"
    assert "SPY" in result["symbols"]
    assert "AAPL" in result["symbols"]


@pytest.mark.asyncio
async def test_watchlist_get_invalid_id_rejected():
    from fastapi import HTTPException
    from app.brokers.alpaca_paper import watchlist_get

    with pytest.raises(HTTPException) as exc_info:
        await watchlist_get("../../etc/passwd")
    assert exc_info.value.status_code == 400


# ---------------------------------------------------------------------------
# watchlist_create()
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_watchlist_create_success():
    from app.brokers.alpaca_paper import watchlist_create

    with (
        patch("app.brokers.alpaca_paper.configured"),
        patch("app.brokers.alpaca_paper.mutate", new=AsyncMock(return_value=_WL_ITEM)),
    ):
        result = await watchlist_create("My Watchlist", ["SPY", "AAPL"])

    assert result["watchlistId"] == "wl-abc123"
    assert result["name"] == "My Watchlist"


@pytest.mark.asyncio
async def test_watchlist_create_invalid_symbol_rejected():
    from fastapi import HTTPException
    from app.brokers.alpaca_paper import watchlist_create

    with pytest.raises(HTTPException) as exc_info:
        await watchlist_create("Test", ["'; DROP TABLE --"])
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_watchlist_create_too_many_symbols():
    from fastapi import HTTPException
    from app.brokers.alpaca_paper import watchlist_create

    symbols = [f"SY{i:02d}" for i in range(51)]
    with pytest.raises(HTTPException) as exc_info:
        await watchlist_create("Big List", symbols)
    assert exc_info.value.status_code == 400


# ---------------------------------------------------------------------------
# watchlist_update()
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_watchlist_update_success():
    from app.brokers.alpaca_paper import watchlist_update

    updated = {**_WL_ITEM, "name": "Updated Name", "assets": [{"symbol": "NVDA"}]}
    with (
        patch("app.brokers.alpaca_paper.configured"),
        patch("app.brokers.alpaca_paper.mutate", new=AsyncMock(return_value=updated)),
    ):
        result = await watchlist_update("wl-abc123", "Updated Name", ["NVDA"])

    assert result["name"] == "Updated Name"
    assert "NVDA" in result["symbols"]


# ---------------------------------------------------------------------------
# watchlist_delete()
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_watchlist_delete_success():
    from app.brokers.alpaca_paper import watchlist_delete

    with (
        patch("app.brokers.alpaca_paper.configured"),
        patch("app.brokers.alpaca_paper.mutate", new=AsyncMock(return_value=None)),
    ):
        result = await watchlist_delete("wl-abc123")

    assert result is None


# ---------------------------------------------------------------------------
# watchlist_sync() — find-or-create then replace
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_watchlist_sync_creates_when_not_found():
    from app.brokers.alpaca_paper import watchlist_sync

    with (
        patch("app.brokers.alpaca_paper.configured"),
        patch("app.brokers.alpaca_paper.read", new=AsyncMock(return_value=[])),
        patch("app.brokers.alpaca_paper.mutate", new=AsyncMock(return_value=_WL_ITEM)) as mock_mutate,
    ):
        result = await watchlist_sync("My Watchlist", ["SPY"])

    # Should have called POST (create)
    mock_mutate.assert_called_once()
    call_kwargs = mock_mutate.call_args
    assert call_kwargs[0][0] == "/watchlists"
    assert result["name"] == "My Watchlist"


@pytest.mark.asyncio
async def test_watchlist_sync_updates_when_found():
    from app.brokers.alpaca_paper import watchlist_sync

    existing = [{"id": "wl-abc123", "name": "My Watchlist"}]
    updated = {**_WL_ITEM, "assets": [{"symbol": "SPY"}, {"symbol": "QQQ"}]}

    with (
        patch("app.brokers.alpaca_paper.configured"),
        patch("app.brokers.alpaca_paper.read", new=AsyncMock(return_value=existing)),
        patch("app.brokers.alpaca_paper.mutate", new=AsyncMock(return_value=updated)) as mock_mutate,
    ):
        result = await watchlist_sync("My Watchlist", ["SPY", "QQQ"])

    # Should have called PUT (update)
    call_kwargs = mock_mutate.call_args
    assert "/watchlists/wl-abc123" in call_kwargs[0][0]
    assert "QQQ" in result["symbols"]


@pytest.mark.asyncio
async def test_watchlist_sync_invalid_name_rejected():
    from fastapi import HTTPException
    from app.brokers.alpaca_paper import watchlist_sync

    with pytest.raises(HTTPException) as exc_info:
        await watchlist_sync("A" * 200, ["SPY"])
    assert exc_info.value.status_code == 400
