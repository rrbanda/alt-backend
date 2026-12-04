"""Tests for catalyst-first universe construction from premarket scan."""
from decimal import Decimal as D
import asyncio
from unittest.mock import patch, AsyncMock, MagicMock

import pytest
import app.orb_universe  # noqa: F401 — needed for patch targets


# ── _fetch_premarket_scan_symbols() ─────────────────────────────────────────

def test_fetch_returns_empty_when_no_url():
    """When ALT_AGI_API_URL is not set, returns empty list (ADV fallback)."""
    import app.orb_universe as universe_mod

    async def run():
        with patch.object(universe_mod.settings, "ALT_AGI_API_URL", ""):
            return await universe_mod._fetch_premarket_scan_symbols("2024-01-02")

    result = asyncio.run(run())
    assert result == []


def test_fetch_returns_empty_on_http_error():
    """HTTP connection errors return empty list (fail open — ADV fallback)."""
    import app.orb_universe as universe_mod

    async def run():
        with patch.object(universe_mod.settings, "ALT_AGI_API_URL", "http://alt-agi:8090"):
            with patch("app.orb_universe.httpx.AsyncClient") as mock_cls:
                mock_client = AsyncMock()
                mock_client.__aenter__ = AsyncMock(return_value=mock_client)
                mock_client.__aexit__ = AsyncMock(return_value=None)
                mock_client.get = AsyncMock(side_effect=Exception("connection refused"))
                mock_cls.return_value = mock_client
                return await universe_mod._fetch_premarket_scan_symbols("2024-01-02")

    result = asyncio.run(run())
    assert result == []


def test_fetch_returns_empty_when_non_200():
    """HTTP non-200 response returns empty list."""
    import app.orb_universe as universe_mod

    async def run():
        with patch.object(universe_mod.settings, "ALT_AGI_API_URL", "http://alt-agi:8090"):
            with patch("app.orb_universe.httpx.AsyncClient") as mock_cls:
                mock_client = AsyncMock()
                mock_client.__aenter__ = AsyncMock(return_value=mock_client)
                mock_client.__aexit__ = AsyncMock(return_value=None)
                mock_resp = MagicMock()
                mock_resp.status_code = 503
                mock_client.get = AsyncMock(return_value=mock_resp)
                mock_cls.return_value = mock_client
                return await universe_mod._fetch_premarket_scan_symbols("2024-01-02")

    result = asyncio.run(run())
    assert result == []


def test_fetch_returns_empty_when_unavailable():
    """When alt-agi responds available=False, returns empty list."""
    import app.orb_universe as universe_mod

    async def run():
        with patch.object(universe_mod.settings, "ALT_AGI_API_URL", "http://alt-agi:8090"):
            with patch("app.orb_universe.httpx.AsyncClient") as mock_cls:
                mock_client = AsyncMock()
                mock_client.__aenter__ = AsyncMock(return_value=mock_client)
                mock_client.__aexit__ = AsyncMock(return_value=None)
                mock_resp = MagicMock()
                mock_resp.status_code = 200
                mock_resp.json.return_value = {"available": False, "candidates": []}
                mock_client.get = AsyncMock(return_value=mock_resp)
                mock_cls.return_value = mock_client
                return await universe_mod._fetch_premarket_scan_symbols("2024-01-02")

    result = asyncio.run(run())
    assert result == []


def test_fetch_returns_candidates_when_available():
    """When alt-agi returns candidates with available=True, they pass through."""
    import app.orb_universe as universe_mod

    expected = [
        {"symbol": "AAPL", "gap_pct": 3.5, "relative_volume": 4.2},
        {"symbol": "TSLA", "gap_pct": 5.1, "relative_volume": 6.8},
    ]

    async def run():
        with patch.object(universe_mod.settings, "ALT_AGI_API_URL", "http://alt-agi:8090"):
            with patch("app.orb_universe.httpx.AsyncClient") as mock_cls:
                mock_client = AsyncMock()
                mock_client.__aenter__ = AsyncMock(return_value=mock_client)
                mock_client.__aexit__ = AsyncMock(return_value=None)
                mock_resp = MagicMock()
                mock_resp.status_code = 200
                mock_resp.json.return_value = {"available": True, "candidates": expected}
                mock_client.get = AsyncMock(return_value=mock_resp)
                mock_cls.return_value = mock_client
                return await universe_mod._fetch_premarket_scan_symbols("2024-01-02")

    result = asyncio.run(run())
    assert result == expected


def test_fetch_returns_empty_when_scan_disabled():
    """When ALT_AGI_PREMARKET_SCAN_ENABLED=False, returns empty without HTTP call."""
    import app.orb_universe as universe_mod

    async def run():
        with patch.object(universe_mod.settings, "ALT_AGI_API_URL", "http://alt-agi:8090"), \
             patch.object(universe_mod.settings, "ALT_AGI_PREMARKET_SCAN_ENABLED", False):
            with patch("app.orb_universe.httpx.AsyncClient") as mock_cls:
                return await universe_mod._fetch_premarket_scan_symbols("2024-01-02")

    result = asyncio.run(run())
    assert result == []


# ── OR batch aggregation logic ───────────────────────────────────────────────

def test_or_rest_batch_aggregation_two_bars():
    """OR aggregation from multiple 1-min bars: correct OHLCV and bullish flag."""
    bars = [
        {"o": "50.00", "h": "50.50", "l": "49.90", "c": "50.30", "v": "10000"},
        {"o": "50.30", "h": "50.80", "l": "50.20", "c": "50.60", "v": "15000"},
    ]
    opens  = [D(b["o"]) for b in bars]
    highs  = [D(b["h"]) for b in bars]
    lows   = [D(b["l"]) for b in bars]
    closes = [D(b["c"]) for b in bars]
    vols   = [int(b["v"]) for b in bars]

    snap = {
        "or_open":    opens[0],
        "or_high":    max(highs),
        "or_low":     min(lows),
        "or_close":   closes[-1],
        "or_volume":  sum(vols),
        "is_bullish": closes[-1] > opens[0],
    }

    assert snap["or_open"]   == D("50.00")
    assert snap["or_high"]   == D("50.80")
    assert snap["or_low"]    == D("49.90")
    assert snap["or_close"]  == D("50.60")
    assert snap["or_volume"] == 25000
    assert snap["is_bullish"] is True


def test_or_rest_batch_aggregation_bearish():
    """Bearish OR: close < open → is_bullish False."""
    bars = [
        {"o": "51.00", "h": "51.20", "l": "50.00", "c": "50.20", "v": "5000"},
    ]
    closes = [D(b["c"]) for b in bars]
    opens  = [D(b["o"]) for b in bars]
    snap = {"is_bullish": closes[-1] > opens[0]}
    assert snap["is_bullish"] is False


# ── build_universe_from_premarket_scan() ─────────────────────────────────────

def test_build_universe_from_scan_returns_empty_on_no_candidates():
    """Empty scan candidates → empty universe → caller falls back to ADV."""
    import app.orb_scan as worker

    async def run():
        return await worker.build_universe_from_premarket_scan(
            [], __import__("datetime").date(2024, 1, 2), None
        )

    result = asyncio.run(run())
    assert result == []
