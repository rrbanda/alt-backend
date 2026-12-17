"""Worker alerts to alt-agi carry the worker's bearer token; third-party webhooks never do."""
from __future__ import annotations

import httpx
import pytest

from app import alerting


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    alerting._last_sent.clear()
    monkeypatch.setattr(alerting.settings, "ALT_AGI_API_URL", "http://alt-agi:8090", raising=False)
    monkeypatch.setattr(alerting.settings, "ALT_AGI_API_TOKEN", "tok-worker-123", raising=False)


def _capture(monkeypatch):
    seen: list[httpx.Request] = []
    real = httpx.AsyncClient

    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(lambda r: (seen.append(r), httpx.Response(202))[1])
        return real(*a, **kw)
    monkeypatch.setattr(alerting.httpx, "AsyncClient", factory)
    return seen


async def test_bearer_sent_to_alt_agi(monkeypatch):
    monkeypatch.setattr(alerting.settings, "ALTOGUARDA_ALERT_WEBHOOK_URL",
                        "http://alt-agi:8090/v1/ops/alerts/worker", raising=False)
    seen = _capture(monkeypatch)
    assert await alerting.notify("session_crash", "boom")
    assert seen[0].headers["authorization"] == "Bearer tok-worker-123"


@pytest.mark.parametrize("url", ["https://hooks.example.com/x", "http://alt-agi:9999/x",
                                 "https://alt-agi:8090/x"])
async def test_no_token_to_other_origins(monkeypatch, url):
    monkeypatch.setattr(alerting.settings, "ALTOGUARDA_ALERT_WEBHOOK_URL", url, raising=False)
    seen = _capture(monkeypatch)
    assert await alerting.notify("session_crash", "boom")
    assert "authorization" not in seen[0].headers
