"""Trading code alerts via ``fire()``: it must never wait for the webhook.

Review finding (2026-12-17): 13 of 14 worker alert call sites awaited the webhook
inline, so a black-holed endpoint delayed e.g. closing an untracked short by the 5 s
timeout per symbol. And the throttle was stamped before sending, so a failed delivery
suppressed that alert for 15 minutes.
"""
from __future__ import annotations

import asyncio
import time

import pytest

from app import alerting


class _SlowClient:
    """Webhook that takes 2 s to answer."""
    sent: list[str] = []

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, json, headers=None):
        await asyncio.sleep(2.0)
        _SlowClient.sent.append(json["event"])

        class _R:
            def raise_for_status(self):
                return None
        return _R()


class _FailingClient(_SlowClient):
    async def post(self, url, json, headers=None):
        raise OSError("alt-agi restarting")


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    alerting._last_sent.clear()
    alerting._in_flight.clear()
    _SlowClient.sent = []
    monkeypatch.setattr(alerting.settings, "ALTOGUARDA_ALERT_WEBHOOK_URL", "https://hook",
                        raising=False)


async def test_fire_returns_immediately_while_webhook_is_slow(monkeypatch):
    monkeypatch.setattr(alerting.httpx, "AsyncClient", _SlowClient)
    t0 = time.monotonic()
    alerting.fire("sweep_close", "closing untracked short", symbol="NVDA")
    assert time.monotonic() - t0 < 0.1            # caller (the close) is not delayed
    assert _SlowClient.sent == []                 # delivery still in flight
    assert len(alerting._background) == 1         # referenced until it completes
    await asyncio.wait_for(asyncio.gather(*alerting._background), timeout=5)
    assert _SlowClient.sent == ["sweep_close"]
    assert not alerting._background


async def test_failed_delivery_does_not_start_the_throttle(monkeypatch):
    monkeypatch.setattr(alerting.httpx, "AsyncClient", _FailingClient)
    assert await alerting.notify("session_error", "boom") is False
    assert "session_error:critical:" not in alerting._last_sent
    monkeypatch.setattr(alerting.httpx, "AsyncClient", _SlowClient)
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    assert await alerting.notify("session_error", "boom") is True   # retried, delivered
    assert await alerting.notify("session_error", "boom") is False  # now throttled


async def test_concurrent_duplicate_is_suppressed_while_in_flight(monkeypatch):
    monkeypatch.setattr(alerting.httpx, "AsyncClient", _SlowClient)
    alerting.fire("health_stale", "x")
    alerting.fire("health_stale", "x")            # same key while the first is in flight
    await asyncio.wait_for(asyncio.gather(*alerting._background), timeout=5)
    assert _SlowClient.sent == ["health_stale"]


def test_fire_outside_event_loop_is_a_noop():
    alerting.fire("session_error", "no loop")     # must not raise


_real_sleep = asyncio.sleep


async def _no_sleep(_s):
    await _real_sleep(0)
