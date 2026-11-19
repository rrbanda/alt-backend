"""
WP07 decision surface tests — covers U1, U2, ENTRY-1, liveness.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

app = create_app()
client = TestClient(app)


def test_liveness_public_no_account_data():
    """BT5/ENTRY-1: /health returns no account alias, balance, session, or broker detail."""
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    forbidden = ["account", "balance", "session", "broker", "alias", "token"]
    body_str = str(body).lower()
    for field in forbidden:
        assert field not in body_str, f"Forbidden field '{field}' in liveness response"


def test_capabilities_public_no_account_data():
    """ENTRY-1/U3: /capabilities returns no account aliases, balances, orders, or tokens."""
    resp = client.get("/api/v1/capabilities")
    assert resp.status_code == 200
    for cap in resp.json()["items"]:
        cap_str = str(cap).lower()
        assert "account_id" not in cap_str
        assert "balance" not in cap_str
        assert "token" not in cap_str
        assert "order" not in cap_str


def test_capabilities_status_not_inferred_from_paper_run():
    """ENTRY-2: paper_trading must not be VERIFIED without E04."""
    resp = client.get("/api/v1/capabilities")
    assert resp.status_code == 200
    paper_caps = [c for c in resp.json()["items"] if c.get("task") == "paper_trading"]
    assert paper_caps
    for cap in paper_caps:
        assert cap["status"] != "VERIFIED", (
            "paper_trading cannot be VERIFIED without E04 evidence"
        )


def test_live_trading_capability_unsupported():
    """Q1 deferred: live trading must be UNSUPPORTED."""
    resp = client.get("/api/v1/capabilities")
    assert resp.status_code == 200
    live_caps = [c for c in resp.json()["items"] if c.get("task") == "live_trading"]
    assert live_caps
    for cap in live_caps:
        assert cap["status"] == "UNSUPPORTED"


def test_authenticated_route_without_token_returns_401():
    """Unauthenticated access to scope-scoped route must return 401."""
    resp = client.get("/api/v1/accounts")
    assert resp.status_code == 401
    body = resp.json()
    assert "error" in str(body)
