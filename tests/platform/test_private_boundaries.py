"""Desk assertion boundaries on the surviving authenticated desk surface (/api/v1/market/*).

Only the enrolled owner, in this installation's scope and mode, gets past require_auth;
a foreign scope or a different subject is 403 and a publisher API key is not a desk identity.
"""

from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from jose import jwt

from app.auth import settings
from app.main import create_app


def _token(scope, subject, audience="alt-backend"):
    now = int(datetime.now(UTC).timestamp())
    return jwt.encode({"sub": subject, "iss": "alpharadar-desk", "aud": audience,
                       "mode": "PAPER", "scope": scope, "iat": now, "exp": now + 60},
                      settings.NEXTAUTH_SECRET, algorithm="HS256")


@pytest.mark.asyncio
async def test_owner_and_publisher_boundaries(monkeypatch):
    for key, val in dict(OWNER_SUBJECT="owner-test", INSTALLATION_ID="fixture",
                         ENVIRONMENT="test", NEXTAUTH_SECRET=uuid4().hex, DESK_ASSERTION_SECRET="",
                         DESK_ISSUER="alpharadar-desk", DESK_AUDIENCE="alt-backend",
                         AGENT_API_KEY=uuid4().hex).items():
        monkeypatch.setattr(settings, key, val)
    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        for path in ("/api/v1/market/watchlists", "/api/v1/market/instruments/x",
                     "/api/v1/market/corporate-actions"):
            for token in [_token("test:foreign", "owner-test"), _token(settings.gate_scope, "someone")]:
                resp = await c.get(path, headers={"Authorization": "Bearer " + token})
                assert resp.status_code == 403, (path, resp.text)
            resp = await c.get(path, headers={"X-API-Key": settings.AGENT_API_KEY})
            assert resp.status_code == 401, (path, resp.text)
            resp = await c.get(path, headers={"Authorization": "Bearer " + settings.AGENT_API_KEY})
            assert resp.status_code == 401, (path, resp.text)
        # The owner assertion is accepted: /market/regime then answers with its own 503.
        owner = {"Authorization": "Bearer " + _token(settings.gate_scope, "owner-test")}
        resp = await c.get("/api/v1/market/regime", headers=owner)
        assert resp.status_code == 503, resp.text
