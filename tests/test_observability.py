"""Observability: worker metrics are actually exported, alert rules reference real
metrics, and the critical-event webhook is safe (disabled by default, throttled,
never raises)."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from app import alerting

ROOT = Path(__file__).resolve().parents[1]


def _metric_names() -> set[str]:
    src = (ROOT / "app" / "metrics.py").read_text()
    return set(re.findall(r'"(orb_[a-z_]+)"', src))


def test_alert_rules_only_reference_metrics_that_exist():
    """The old ORBWorkerSilent rule used orb_session_last_active_at, which never existed,
    so the alert could never fire."""
    doc = yaml.safe_load((ROOT / "kube" / "k8s" / "components" / "monitoring" / "orb-alerts.yaml").read_text())
    defined = _metric_names()
    exported = defined | {f"{n}_total" for n in defined} | {f"{n}_bucket" for n in defined}
    for group in doc["spec"]["groups"]:
        for rule in group["rules"]:
            for m in re.findall(r"\b(orb_[a-z_]+)\b", rule["expr"]):
                assert m in exported, (rule["alert"], m)


def test_positions_alert_is_gated_on_session_not_wall_clock():
    doc = yaml.safe_load((ROOT / "kube" / "k8s" / "components" / "monitoring" / "orb-alerts.yaml").read_text())
    rules = {r["alert"]: r for g in doc["spec"]["groups"] for r in g["rules"]}
    expr = rules["ORBPositionsOpenOutsideSession"]["expr"]
    assert "orb_market_session_active == 0" in expr
    assert "absent(orb_worker_heartbeat_timestamp_seconds)" in rules["ORBWorkerDown"]["expr"]


def test_worker_serves_its_own_metrics(monkeypatch):
    import sys
    import types

    from app import orb_worker

    started: list = []
    fake = types.ModuleType("prometheus_client")
    fake.start_http_server = lambda port, addr: started.append((port, addr))  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "prometheus_client", fake)
    monkeypatch.setattr(orb_worker.settings, "ALTOGUARDA_ORB_METRICS_PORT", 9108, raising=False)
    orb_worker._start_metrics_server()
    assert started == [(9108, "0.0.0.0")]
    started.clear()
    monkeypatch.setattr(orb_worker.settings, "ALTOGUARDA_ORB_METRICS_PORT", 0, raising=False)
    orb_worker._start_metrics_server()
    assert started == []                                     # 0 = off


def test_worker_pod_exposes_metrics_port():
    docs = yaml.safe_load_all((ROOT / "kube" / "services.yaml").read_text())
    pod = next(d for d in docs if d and d["metadata"]["name"] == "orb-worker")
    ports = pod["spec"]["containers"][0]["ports"]
    assert any(p["containerPort"] == 9108 for p in ports)


class _Resp:
    def raise_for_status(self):
        return None


class _Client:
    sent: list = []

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, json):
        _Client.sent.append((url, json))
        return _Resp()


def _set_url(monkeypatch, url: str) -> None:
    monkeypatch.setattr(alerting.settings, "ALTOGUARDA_ALERT_WEBHOOK_URL", url, raising=False)


@pytest.fixture(autouse=True)
def _reset():
    alerting._last_sent.clear()
    _Client.sent = []


async def test_notify_disabled_without_url(monkeypatch):
    _set_url(monkeypatch, "")
    assert await alerting.notify("x", "y") is False


async def test_notify_posts_and_throttles(monkeypatch):
    _set_url(monkeypatch, "https://hook")
    monkeypatch.setattr(alerting.httpx, "AsyncClient", _Client)
    assert await alerting.notify("session_error", "boom", date="2026-12-17") is True
    assert await alerting.notify("session_error", "boom again") is False      # throttled
    url, payload = _Client.sent[0]
    assert url == "https://hook" and payload["event"] == "session_error"
    assert "[CRITICAL]" in payload["text"] and "date=2026-12-17" in payload["text"]
    assert len(_Client.sent) == 1


async def test_notify_never_raises(monkeypatch):
    class _Boom(_Client):
        async def post(self, url, json):
            raise OSError("network down")

    _set_url(monkeypatch, "https://hook")
    monkeypatch.setattr(alerting.httpx, "AsyncClient", _Boom)
    assert await alerting.notify("worker_lock_lost", "x") is False


async def test_alt_agi_failures_are_counted(monkeypatch):
    from app.services import intelligence_consumer as ic

    counted: list = []

    class _Counter:
        def labels(self, endpoint):
            counted.append(endpoint)
            return self

        def inc(self):
            return None

    class _FailClient(_Client):
        async def get(self, *a, **k):
            raise OSError("alt-agi down")

    monkeypatch.setattr("app.metrics.orb_intel_fetch_failures", _Counter())
    monkeypatch.setattr(ic.httpx, "AsyncClient", _FailClient)
    consumer = ic.IntelligenceConsumer.__new__(ic.IntelligenceConsumer)
    consumer._base, consumer._token = "http://agi", ""
    with pytest.raises(OSError):
        await consumer._get("/v1/intelligence")
    assert counted == ["/v1/intelligence"]
