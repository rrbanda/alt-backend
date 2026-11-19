from datetime import datetime, timezone
from uuid import uuid4

import httpx
import pytest
from jose import jwt

from app.auth import settings
from app.database import get_db
from app.main import create_app
from app.models.account import Account
from app.models.order import OrderProjection
from app.models.ticket import Ticket, TicketLeg


def _token(scope, subject, audience="alt-backend"):
    now = int(datetime.now(timezone.utc).timestamp())
    return jwt.encode({"sub": subject, "iss": "alpharadar-desk", "aud": audience,
                       "mode": "PAPER", "scope": scope, "iat": now, "exp": now + 60},
                      settings.NEXTAUTH_SECRET, algorithm="HS256")


@pytest.mark.asyncio
async def test_owner_and_publisher_boundaries(db, monkeypatch):
    for key, val in dict(OWNER_SUBJECT="owner-test", INSTALLATION_ID="fixture",
                         ENVIRONMENT="test", NEXTAUTH_SECRET=uuid4().hex,
                         AGENT_API_KEY=uuid4().hex).items():
        monkeypatch.setattr(settings, key, val)
    app = create_app()
    async def session():
        yield db
    app.dependency_overrides[get_db] = session
    for scope, suffix in [(settings.gate_scope, "mine"), ("test:foreign", "other")]:
        db.add(Account(id=suffix, scope=scope, name=suffix, type="TAXABLE"))
        db.add(Ticket(id="t-"+suffix, scope=scope, instrument_id="inst", display_ticker="EX",
                      bound_price=12, stop_price=11, proposed_shares=1, idempotency_key=suffix))
        await db.flush()
        db.add(TicketLeg(id="l-"+suffix, ticket_id="t-"+suffix, account_id=suffix,
                         side="BUY", quantity=1))
        await db.flush()
        db.add(OrderProjection(id="o-"+suffix, leg_id="l-"+suffix, status="INTENT",
                               updated_at=datetime.now(timezone.utc)))
    await db.commit()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        for token in [_token("test:foreign", "owner-test"), _token(settings.gate_scope, "someone")]:
            assert (await c.get("/api/v1/orders", headers={"Authorization": "Bearer "+token})).status_code == 403
        assert (await c.get("/api/v1/orders", headers={"X-API-Key": settings.AGENT_API_KEY})).status_code == 401
        owner = {"Authorization": "Bearer "+_token(settings.gate_scope, "owner-test")}
        assert (await c.get("/api/v1/orders/o-other", headers=owner)).status_code == 404
        assert (await c.post("/api/v1/accounts/other/disconnect", headers=owner)).status_code == 404
        assert (await c.get("/api/v1/audit/events?scope=test:foreign", headers=owner)).status_code == 403
        own = await c.get("/api/v1/orders/o-mine", headers=owner)
        assert own.status_code == 200 and own.json()["orderId"] == "o-mine"
        assert own.json()["filledUnits"] is None
        page = await c.get("/api/v1/orders", params={"accountId": "mine"}, headers=owner)
        assert [x["orderId"] for x in page.json()["items"]] == ["o-mine"]
        assert (await c.get("/api/v1/positions?accountId=mine", headers=owner)).status_code == 503
        assert (await c.post("/api/v1/controls/freeze", headers=owner)).json()["gate_status"] == "FROZEN"
