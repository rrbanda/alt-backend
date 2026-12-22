"""alt-infra audit 2026-12-20 handovers: order-failure metrics that can fire, pre-initialised
failure counters, application tokens from secret files, and a non-root paper image."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import httpx
import pytest
from prometheus_client import REGISTRY

from app import metrics
from app.orb_utilities import order_failure_reason, record_order_failure

ROOT = Path(__file__).resolve().parents[1]


def _http_error(status: int, message: str = "") -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "https://paper.invalid/v2/orders")
    resp = httpx.Response(status, json={"message": message}, request=req)
    return httpx.HTTPStatusError(message, request=req, response=resp)


def _failed(symbol: str, reason: str) -> float:
    return REGISTRY.get_sample_value(
        "orb_orders_failed_total", {"symbol": symbol, "reason": reason}) or 0.0


@pytest.mark.parametrize(("exc", "reason"), [
    (_http_error(403, "insufficient buying power"), "INSUFFICIENT_BUYING_POWER"),
    (_http_error(422, "something new"), "BROKER_REJECTED"),
    (_http_error(500), "http_500"),
    (httpx.ReadTimeout("t"), "timeout"),
    (RuntimeError("x"), "error"),
])
def test_order_failure_reason_is_bounded(exc: BaseException, reason: str) -> None:
    assert order_failure_reason(exc) == reason


def test_record_order_failure_increments_by_kind_and_reason() -> None:
    before = _failed("ZZOF", "stop:http_503")
    record_order_failure("ZZOF", "stop", _http_error(503))
    record_order_failure("ZZOF", "stop", reason="no_broker_order_id")
    assert _failed("ZZOF", "stop:http_503") == before + 1
    assert _failed("ZZOF", "stop:no_broker_order_id") >= 1


def test_failure_counters_exist_at_zero_before_any_failure() -> None:
    for ep in metrics.INTEL_ENDPOINTS:
        assert REGISTRY.get_sample_value(
            "orb_intel_fetch_failures_total", {"endpoint": ep}) is not None
    assert REGISTRY.get_sample_value(
        "orb_orders_failed_total", {"symbol": "", "reason": "none"}) == 0.0


def test_every_intel_path_is_pre_initialised() -> None:
    src = (ROOT / "app" / "services" / "intelligence_consumer.py").read_text()
    for path in ('"/v1/intelligence"', '"/v1/market-data/catalyst-vetoes"'):
        assert path in src
    assert '("eligibility", "event-calendar")' in src
    assert set(metrics.INTEL_ENDPOINTS) == {
        "/v1/intelligence", "/v1/market-data/catalyst-vetoes",
        "/v1/market-data/eligibility", "/v1/market-data/event-calendar"}


def _runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    spec = importlib.util.spec_from_file_location("paper_runtime", ROOT / "ops/portable/runtime.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    real = mod.Path
    monkeypatch.setattr(mod, "Path", lambda p: tmp_path if str(p) == "/run/secrets" else real(p))
    monkeypatch.setenv("ENVIRONMENT", "paper")
    monkeypatch.setenv("TRADING_MODE", "PAPER")
    return mod


@pytest.mark.parametrize(("env", "fname"), [
    ("ALT_AGI_API_TOKEN", "alt_agi_token"),
    ("AGENT_API_KEY", "agent_api_key"),
    ("DESK_ASSERTION_SECRET", "desk_assertion_secret"),
])
def test_application_tokens_load_from_secret_files(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: str, fname: str) -> None:
    mod = _runtime(tmp_path, monkeypatch)
    monkeypatch.delenv(env, raising=False)
    (tmp_path / fname).write_text("s3cret\n")
    mod.configure("api")
    import os
    assert os.environ[env] == "s3cret"


def test_env_still_wins_over_the_secret_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _runtime(tmp_path, monkeypatch)
    monkeypatch.setenv("ALT_AGI_API_TOKEN", "from-env")
    (tmp_path / "alt_agi_token").write_text("from-file")
    mod.configure("orb-worker")
    import os
    assert os.environ["ALT_AGI_API_TOKEN"] == "from-env"


def test_paper_image_runs_as_nobody() -> None:
    cf = ROOT / "Containerfile.paper"
    if not cf.exists():   # the release job runs the suite inside the image, without build files
        pytest.skip("Containerfile.paper is not present (running inside the image)")
    lines = [ln.strip() for ln in cf.read_text().splitlines()]
    user = [ln for ln in lines if ln.startswith("USER ")]
    assert user == ["USER 65534:65534"]
    assert lines.index(user[0]) < next(i for i, ln in enumerate(lines) if ln.startswith("ENTRYPOINT"))
