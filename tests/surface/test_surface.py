"""
WP07 decision surface tests — public liveness and authenticated desk reads.
"""

from __future__ import annotations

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


def test_authenticated_route_without_token_returns_401():
    """Unauthenticated access to scope-scoped route must return 401."""
    resp = client.get("/api/v1/market/watchlists")
    assert resp.status_code == 401
    body = resp.json()
    assert "error" in str(body)
