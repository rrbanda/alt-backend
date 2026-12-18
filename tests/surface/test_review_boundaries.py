"""WP07/U2, BT5: absent observations do not become successful API results."""

import pytest
from fastapi.testclient import TestClient

from app.auth import User, require_auth
from app.main import create_app


@pytest.fixture
def owner_client() -> TestClient:
    app = create_app()
    # Exercise projection behavior; identity acceptance is tested separately.
    app.dependency_overrides[require_auth] = lambda: User("owner", None, "paper:test")
    return TestClient(app)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/market/clock"),
        ("GET", "/market/calendar"),
        ("GET", "/market/quotes"),
        ("GET", "/market/regime"),
        ("GET", "/market/instruments/i/bars"),
        ("GET", "/market/news"),
        ("GET", "/market/corporate-actions"),
    ],
)
def test_unqualified_operation_is_unavailable(
    owner_client: TestClient, method: str, path: str
) -> None:
    response = owner_client.request(method, "/api/v1" + path, json={"evidence_ref": "claim"})
    assert response.status_code == 503
    assert response.json()["error"]


def test_health_alias_and_versioned_contract() -> None:
    client = TestClient(create_app())
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/api/v1/health").json() == {"status": "UP"}

