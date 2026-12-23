"""Alpaca HTTP client for the backtest data layer.

This is the ONLY module in the backtest package that makes network calls.
All callers must go through ``AlpacaClient``; no other module may import httpx.

Rate limiting: token bucket at 180 req/min (Alpaca free plan is 200/min;
the 20-req safety margin absorbs any other processes sharing the API key).

Retry policy:
- HTTP 429: honour Retry-After header if present, else backoff 1,2,4,8,16,32 s
- HTTP 5xx and network errors: same backoff, up to 5 retries
- Other 4xx (400, 401, 403, 404, 422 …): raise immediately, no retry

SIP data restriction: end must be at least 16 minutes in the past.
Every request is validated before being sent.
"""

from __future__ import annotations

import os
import threading
import time as _time
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

PAPER_BASE = "https://paper-api.alpaca.markets"
DATA_BASE = "https://data.alpaca.markets"

# Hosts a market-data-only client may reach (forward confirmation runs hold the paper
# key pair; they must never be able to reach a trading host).
MARKET_DATA_HOSTS: frozenset[str] = frozenset({"data.alpaca.markets"})


class MarketDataHostRefused(RuntimeError):
    """A market-data-only client attempted a non market-data URL."""


class MarketDataOnlyTransport(httpx.BaseTransport):
    """httpx transport that only forwards HTTPS requests to ``MARKET_DATA_HOSTS``.

    Anything else (paper-api / api.alpaca.markets trading hosts, plain http, other
    hosts) raises ``MarketDataHostRefused`` BEFORE any bytes leave the process. The error
    names only the method, scheme and host — never headers, so credentials can't leak.
    """

    def __init__(self, inner: httpx.BaseTransport | None = None) -> None:
        self._inner = inner or httpx.HTTPTransport()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.scheme != "https" or url.host not in MARKET_DATA_HOSTS:
            raise MarketDataHostRefused(
                f"market-data-only client refused {request.method} "
                f"{url.scheme}://{url.host} (allowed: https://"
                f"{', https://'.join(sorted(MARKET_DATA_HOSTS))})")
        return self._inner.handle_request(request)

    def close(self) -> None:
        self._inner.close()


def market_data_client(**kwargs: Any) -> AlpacaClient:
    """An AlpacaClient that can only reach the market-data host (forward runs)."""
    inner = kwargs.pop("_transport", None)
    return AlpacaClient(_transport=MarketDataOnlyTransport(inner), **kwargs)

_SIP_MIN_AGE_SECONDS = 16 * 60   # 16 minutes
_MAX_RETRIES = 5
_BACKOFF_SEQUENCE = (1.0, 2.0, 4.0, 8.0, 16.0, 32.0)
_RATE_LIMIT_PER_MINUTE = 180


# ---------------------------------------------------------------------------
# Token-bucket rate limiter (thread-safe, shared across the process)
# ---------------------------------------------------------------------------


class _TokenBucket:
    """Sliding-window token bucket.

    ``acquire()`` blocks until a token is available. The window is 60 s;
    at most ``per_minute`` tokens are granted in any rolling 60 s window.
    Uses a monotonic clock so it is unaffected by wall-clock adjustments.
    """

    def __init__(self, per_minute: int, _clock: Any = None) -> None:
        self._per_minute = per_minute
        self._lock = threading.Lock()
        self._timestamps: list[float] = []
        self._clock = _clock or _time.monotonic  # injectable for tests

    def acquire(self) -> None:
        while True:
            with self._lock:
                now = self._clock()
                cutoff = now - 60.0
                self._timestamps = [t for t in self._timestamps if t > cutoff]
                if len(self._timestamps) < self._per_minute:
                    self._timestamps.append(now)
                    return
                # Sleep until the oldest token expires
                sleep_for = self._timestamps[0] - cutoff
            _time.sleep(max(0.001, sleep_for))


_global_bucket = _TokenBucket(_RATE_LIMIT_PER_MINUTE)


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class AlpacaClient:
    """Synchronous Alpaca HTTP client with rate limiting, retries, and pagination."""

    def __init__(
        self,
        api_key: str | None = None,
        api_secret: str | None = None,
        *,
        _bucket: _TokenBucket | None = None,
        _transport: httpx.BaseTransport | None = None,
        _now: Any = None,  # injectable clock for tests: () -> datetime (UTC-aware)
    ) -> None:
        key = api_key or os.environ["ALPACA_KEY_ID"]
        secret = api_secret or os.environ["ALPACA_SECRET_KEY"]
        headers = {
            "APCA-API-KEY-ID": key,
            "APCA-API-SECRET-KEY": secret,
            "Accept": "application/json",
        }
        kwargs: dict[str, Any] = {"headers": headers, "timeout": 30.0}
        if _transport is not None:
            kwargs["transport"] = _transport
        self._client = httpx.Client(**kwargs)
        self._bucket = _bucket or _global_bucket
        self._now = _now or (lambda: datetime.now(UTC))

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> AlpacaClient:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    # ── Internal request helpers ────────────────────────────────────────────

    def _check_sip_end(self, end: str | None) -> None:
        """Raise ValueError if end is within 16 minutes of now."""
        if end is None:
            return
        try:
            end_dt = datetime.fromisoformat(end.replace("Z", "+00:00"))
        except ValueError:
            return
        if end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=UTC)
        cutoff = self._now() - timedelta(seconds=_SIP_MIN_AGE_SECONDS)
        if end_dt > cutoff:
            raise ValueError(
                f"SIP restriction: end={end!r} is within 16 minutes of now "
                f"({self._now().isoformat()}). All backtest queries must be historical."
            )

    def _get(self, url: str, params: dict[str, Any] | None = None) -> Any:
        """GET with rate limiting and retry policy. Returns parsed JSON."""
        attempt = 0
        while True:
            self._bucket.acquire()
            try:
                r = self._client.get(url, params=params)
            except (httpx.TimeoutException, httpx.NetworkError):
                if attempt >= _MAX_RETRIES:
                    raise
                delay = _BACKOFF_SEQUENCE[min(attempt, len(_BACKOFF_SEQUENCE) - 1)]
                attempt += 1
                _time.sleep(delay)
                continue

            if r.status_code == 429:
                if attempt >= _MAX_RETRIES:
                    r.raise_for_status()
                retry_after_str = r.headers.get("Retry-After")
                if retry_after_str:
                    try:
                        delay = float(retry_after_str)
                    except ValueError:
                        delay = _BACKOFF_SEQUENCE[min(attempt, len(_BACKOFF_SEQUENCE) - 1)]
                else:
                    delay = _BACKOFF_SEQUENCE[min(attempt, len(_BACKOFF_SEQUENCE) - 1)]
                attempt += 1
                _time.sleep(delay)
                continue

            if r.status_code >= 500:
                if attempt >= _MAX_RETRIES:
                    r.raise_for_status()
                delay = _BACKOFF_SEQUENCE[min(attempt, len(_BACKOFF_SEQUENCE) - 1)]
                attempt += 1
                _time.sleep(delay)
                continue

            r.raise_for_status()
            return r.json()

    # ── Public API ──────────────────────────────────────────────────────────

    def get_assets(
        self,
        status: str = "active",
        asset_class: str = "us_equity",
    ) -> list[dict[str, Any]]:
        """Fetch all assets. ``status`` should be called twice: 'active' and 'inactive'."""
        params: dict[str, Any] = {"status": status, "asset_class": asset_class}
        data = self._get(f"{PAPER_BASE}/v2/assets", params=params)
        return list(data) if isinstance(data, list) else []

    def get_corporate_actions(self, params: dict[str, Any]) -> dict[str, Any]:
        """One page of ``/v1/corporate-actions`` (pass ``page_token`` to continue)."""
        data = self._get(f"{DATA_BASE}/v1/corporate-actions", params=params)
        return dict(data) if isinstance(data, dict) else {}

    def get_bars(
        self,
        symbols: list[str],
        start: str,
        end: str,
        timeframe: str = "1Day",
        feed: str = "sip",
        adjustment: str = "split",
        limit: int = 10000,
    ) -> dict[str, list[dict[str, Any]]]:
        """Fetch multi-symbol bars with automatic pagination.

        Returns ``{symbol: [bar, ...]}`` in ascending time order.
        Validates the SIP 16-minute restriction on ``end``.
        """
        self._check_sip_end(end)

        params: dict[str, Any] = {
            "symbols": ",".join(symbols),
            "timeframe": timeframe,
            "start": start,
            "end": end,
            "feed": feed,
            "adjustment": adjustment,
            "limit": limit,
            "sort": "asc",
        }

        result: dict[str, list[dict[str, Any]]] = {s: [] for s in symbols}
        page_token: str | None = None

        while True:
            if page_token:
                params["page_token"] = page_token
            elif "page_token" in params:
                del params["page_token"]

            data = self._get(f"{DATA_BASE}/v2/stocks/bars", params=params)

            bars_by_sym: dict[str, list[dict[str, Any]]] = data.get("bars") or {}
            for sym, bars in bars_by_sym.items():
                result.setdefault(sym, []).extend(bars)

            page_token = data.get("next_page_token")
            if not page_token:
                break

        return result
