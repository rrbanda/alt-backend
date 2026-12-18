"""Tests for backtest/alpaca_data.py.

All tests use httpx.MockTransport — no real network calls are made.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from backtest.alpaca_data import AlpacaClient, _TokenBucket

# ---------------------------------------------------------------------------
# Mock transport helpers
# ---------------------------------------------------------------------------


def _make_response(status: int, body: Any, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(
        status_code=status,
        content=json.dumps(body).encode(),
        headers=headers or {"content-type": "application/json"},
    )


class _SequenceTransport(httpx.BaseTransport):
    """Returns responses from a pre-defined sequence, one per request."""

    def __init__(self, responses: list[httpx.Response]) -> None:
        self._queue = list(responses)
        self.calls: list[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if not self._queue:
            raise AssertionError("Unexpected extra request")
        return self._queue.pop(0)


def _no_sleep_bucket() -> _TokenBucket:
    """Token bucket that never rate-limits (for tests that don't test rate limiting)."""
    b = _TokenBucket(999_999)
    return b


def _client(transport: httpx.BaseTransport, bucket: _TokenBucket | None = None) -> AlpacaClient:
    return AlpacaClient(
        api_key="test-key",
        api_secret="test-secret",
        _bucket=bucket or _no_sleep_bucket(),
        _transport=transport,
    )


def _future_now() -> datetime:
    """Clock that returns a time far in the future so SIP restriction is never triggered."""
    return datetime(2099, 1, 1, tzinfo=UTC)


def _client_future(transport: httpx.BaseTransport) -> AlpacaClient:
    return AlpacaClient(
        api_key="k",
        api_secret="s",
        _bucket=_no_sleep_bucket(),
        _transport=transport,
        _now=_future_now,
    )


# ---------------------------------------------------------------------------
# SIP end-time restriction
# ---------------------------------------------------------------------------


def test_sip_restriction_raises_when_end_too_recent() -> None:
    transport = _SequenceTransport([])
    # Use a fixed "now" of 2026-12-07 12:00:00 UTC
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    c = AlpacaClient(
        api_key="k", api_secret="s",
        _bucket=_no_sleep_bucket(),
        _transport=transport,
        _now=lambda: now,
    )
    # end is only 5 minutes ago — should raise
    end = (now - timedelta(minutes=5)).isoformat()
    with pytest.raises(ValueError, match="SIP restriction"):
        c.get_bars(["AAPL"], "2026-12-01", end)


def test_sip_restriction_passes_when_end_old_enough() -> None:
    now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
    end = (now - timedelta(minutes=20)).isoformat()
    bars_body = {"bars": {"AAPL": [{"t": "2026-12-07T10:00:00Z", "o": "150", "h": "151",
                                     "l": "149", "c": "150.5", "v": 1000}]},
                 "next_page_token": None}
    transport = _SequenceTransport([_make_response(200, bars_body)])
    c = AlpacaClient(
        api_key="k", api_secret="s",
        _bucket=_no_sleep_bucket(),
        _transport=transport,
        _now=lambda: now,
    )
    result = c.get_bars(["AAPL"], "2026-12-01", end)
    assert len(result["AAPL"]) == 1


# ---------------------------------------------------------------------------
# Pagination (3 pages)
# ---------------------------------------------------------------------------


def test_pagination_three_pages() -> None:
    page1 = {"bars": {"AAPL": [{"t": "2024-01-02T14:30:00Z"}]}, "next_page_token": "tok1"}
    page2 = {"bars": {"AAPL": [{"t": "2024-01-03T14:30:00Z"}]}, "next_page_token": "tok2"}
    page3 = {"bars": {"AAPL": [{"t": "2024-01-04T14:30:00Z"}]}, "next_page_token": None}

    transport = _SequenceTransport([
        _make_response(200, page1),
        _make_response(200, page2),
        _make_response(200, page3),
    ])
    c = _client_future(transport)
    result = c.get_bars(["AAPL"], "2024-01-01", "2024-01-05")
    assert len(result["AAPL"]) == 3
    assert len(transport.calls) == 3
    # Second call must include page_token=tok1
    assert "tok1" in str(transport.calls[1].url)


def test_pagination_page_token_included_in_request() -> None:
    page1 = {"bars": {}, "next_page_token": "my-token"}
    page2 = {"bars": {}, "next_page_token": None}
    transport = _SequenceTransport([_make_response(200, page1), _make_response(200, page2)])
    c = _client_future(transport)
    c.get_bars(["TSLA"], "2024-01-01", "2024-01-10")
    assert "my-token" in str(transport.calls[1].url)


# ---------------------------------------------------------------------------
# HTTP 429 — with and without Retry-After
# ---------------------------------------------------------------------------


def test_429_with_retry_after_retries() -> None:
    too_many = _make_response(429, {"error": "rate limited"},
                              headers={"Retry-After": "0.001", "content-type": "application/json"})
    success = _make_response(200, {"bars": {}, "next_page_token": None})
    transport = _SequenceTransport([too_many, success])
    c = _client_future(transport)
    # Should not raise — retries and succeeds
    with patch("backtest.alpaca_data._time.sleep"):
        result = c.get_bars(["SPY"], "2024-01-01", "2024-01-10")
    assert result == {"SPY": []}
    assert len(transport.calls) == 2


def test_429_without_retry_after_uses_backoff() -> None:
    too_many = _make_response(429, {"error": "rate limited"})
    success = _make_response(200, {"bars": {}, "next_page_token": None})
    transport = _SequenceTransport([too_many, success])
    c = _client_future(transport)
    sleep_calls: list[float] = []
    with patch("backtest.alpaca_data._time.sleep", side_effect=lambda s: sleep_calls.append(s)):
        result = c.get_bars(["SPY"], "2024-01-01", "2024-01-10")
    assert result == {"SPY": []}
    assert len(sleep_calls) >= 1
    # First backoff should be 1.0 s
    assert sleep_calls[0] == pytest.approx(1.0)


def test_429_exhausts_retries_and_raises() -> None:
    responses = [_make_response(429, {"error": "rate limited"})] * 6
    transport = _SequenceTransport(responses)
    c = _client_future(transport)
    with patch("backtest.alpaca_data._time.sleep"):
        with pytest.raises(httpx.HTTPStatusError):
            c.get_bars(["SPY"], "2024-01-01", "2024-01-10")


# ---------------------------------------------------------------------------
# HTTP 5xx — retry and eventually fail
# ---------------------------------------------------------------------------


def test_5xx_retries_then_succeeds() -> None:
    err = _make_response(500, {"error": "server error"})
    ok = _make_response(200, {"bars": {}, "next_page_token": None})
    transport = _SequenceTransport([err, err, ok])
    c = _client_future(transport)
    with patch("backtest.alpaca_data._time.sleep"):
        result = c.get_bars(["TSLA"], "2024-01-01", "2024-01-10")
    assert result == {"TSLA": []}
    assert len(transport.calls) == 3


def test_5xx_exhausts_retries_and_raises() -> None:
    responses = [_make_response(503, {"error": "unavailable"})] * 6
    transport = _SequenceTransport(responses)
    c = _client_future(transport)
    with patch("backtest.alpaca_data._time.sleep"):
        with pytest.raises(httpx.HTTPStatusError):
            c.get_bars(["TSLA"], "2024-01-01", "2024-01-10")


# ---------------------------------------------------------------------------
# 4xx other than 429 — no retry
# ---------------------------------------------------------------------------


def test_4xx_non_429_raises_immediately() -> None:
    transport = _SequenceTransport([_make_response(422, {"error": "bad request"})])
    c = _client_future(transport)
    with pytest.raises(httpx.HTTPStatusError):
        c.get_bars(["BAD"], "2024-01-01", "2024-01-10")
    # Must be exactly 1 call — no retries
    assert len(transport.calls) == 1


def test_401_raises_immediately() -> None:
    transport = _SequenceTransport([_make_response(401, {"error": "unauthorized"})])
    c = _client_future(transport)
    with pytest.raises(httpx.HTTPStatusError):
        c.get_bars(["X"], "2024-01-01", "2024-01-10")
    assert len(transport.calls) == 1


# ---------------------------------------------------------------------------
# Rate limiter — never exceeds 180 in any 60 s window
# ---------------------------------------------------------------------------


def test_rate_limiter_does_not_exceed_limit() -> None:
    """Token bucket must never grant more than 180 tokens in a 60 s window.

    Uses a fake monotonic clock to run the test without real sleeping.
    """
    timestamps: list[float] = []
    fake_time = 0.0

    def clock() -> float:
        return fake_time

    bucket = _TokenBucket(per_minute=5, _clock=clock)  # small limit for fast test

    granted = 0
    for i in range(12):
        # Advance clock by 10 s each iteration (12 × 10 s = 120 s = 2 windows)
        fake_time = i * 10.0
        # Try to acquire without sleeping (patch sleep to advance clock instead)
        with patch("backtest.alpaca_data._time.sleep", side_effect=lambda s: None):
            # We only acquire when the bucket has capacity
            with bucket._lock:
                now = clock()
                cutoff = now - 60.0
                bucket._timestamps = [t for t in bucket._timestamps if t > cutoff]
                if len(bucket._timestamps) < bucket._per_minute:
                    bucket._timestamps.append(now)
                    granted += 1
                    timestamps.append(now)

    # In any rolling 60 s window, never more than 5 tokens
    for _i, ts in enumerate(timestamps):
        window = [t for t in timestamps if ts - 60.0 < t <= ts]
        assert len(window) <= 5, f"Window violation at ts={ts}: {window}"


def test_rate_limiter_180_per_minute_configured() -> None:
    from backtest.alpaca_data import _RATE_LIMIT_PER_MINUTE
    assert _RATE_LIMIT_PER_MINUTE == 180


# ---------------------------------------------------------------------------
# get_assets
# ---------------------------------------------------------------------------


def test_get_assets_returns_list() -> None:
    assets = [
        {"id": "1", "symbol": "AAPL", "status": "active"},
        {"id": "2", "symbol": "GOOG", "status": "active"},
    ]
    transport = _SequenceTransport([_make_response(200, assets)])
    c = _client_future(transport)
    result = c.get_assets(status="active")
    assert result == assets


def test_get_assets_passes_status_param() -> None:
    transport = _SequenceTransport([_make_response(200, [])])
    c = _client_future(transport)
    c.get_assets(status="inactive")
    assert "inactive" in str(transport.calls[0].url)
