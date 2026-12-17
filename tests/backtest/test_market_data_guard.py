"""Forward runs hold the paper key pair: the client must only reach the data host."""
from __future__ import annotations

from datetime import UTC

import httpx
import pytest

from backtest.alpaca_data import (
    MARKET_DATA_HOSTS,
    MarketDataHostRefused,
    MarketDataOnlyTransport,
    market_data_client,
)

SECRET = "sk-test-secret-value-never-logged"


def _ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"bars": {}, "next_page_token": None})


def _client(seen: list[httpx.Request]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _ok(request)
    return httpx.Client(transport=MarketDataOnlyTransport(httpx.MockTransport(handler)),
                        headers={"APCA-API-SECRET-KEY": SECRET})


def test_allows_only_https_market_data_host():
    assert MARKET_DATA_HOSTS == frozenset({"data.alpaca.markets"})
    seen: list[httpx.Request] = []
    r = _client(seen).get("https://data.alpaca.markets/v2/stocks/bars")
    assert r.status_code == 200 and len(seen) == 1


@pytest.mark.parametrize("url", [
    "https://paper-api.alpaca.markets/v2/orders",
    "https://api.alpaca.markets/v2/orders",
    "https://paper-api.alpaca.markets/v2/assets",
    "http://data.alpaca.markets/v2/stocks/bars",
    "https://data.alpaca.markets.evil.example/v2/stocks/bars",
    "https://example.com/",
])
def test_refuses_trading_and_other_hosts_before_sending(url):
    seen: list[httpx.Request] = []
    with pytest.raises(MarketDataHostRefused) as exc:
        _client(seen).request("POST" if "orders" in url else "GET", url)
    assert seen == []                       # nothing left the process
    assert SECRET not in str(exc.value)     # credentials never in the error


def test_market_data_client_get_assets_is_refused(monkeypatch):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _ok(request)
    c = market_data_client(api_key="k", api_secret=SECRET,
                           _transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(MarketDataHostRefused):
            c.get_assets()                   # lives on the paper trading host
    finally:
        c.close()
    assert seen == []


def test_forward_download_subprocess_never_puts_keys_in_argv(monkeypatch, tmp_path):
    import subprocess
    from datetime import date, datetime, timedelta

    from backtest import experiment_runner as er

    captured = {}

    def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        captured["env"] = kw.get("env", {})
        return subprocess.CompletedProcess(cmd, 1)
    monkeypatch.setenv("ALPACA_KEY_ID", "KEYID-xyz")
    monkeypatch.setenv("ALPACA_SECRET_KEY", SECRET)
    monkeypatch.setattr(er.subprocess, "run", fake_run)
    claim = type("C", (), {"experiment_id": "exp-1", "start": date(2026, 12, 1),
                           "end": date(2026, 12, 10)})()
    er.run_forward_download(claim, tmp_path, datetime.now(UTC) + timedelta(hours=5))
    argv = " ".join(map(str, captured["cmd"]))
    assert SECRET not in argv and "KEYID-xyz" not in argv
