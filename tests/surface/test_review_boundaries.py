"""WP07/U2, BT5: absent observations do not become successful API results."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.main import create_app
from app.models.account import Account
from app.models.order import OrderProjection
from app.models.risk import RiskSnapshot
from app.models.ticket import Ticket, TicketLeg
from app.routers import risk
from app.services.projection_service import get_home_next_move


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
        ("GET", "/events/stream"),
        ("GET", "/risk/events"),
        ("POST", "/risk/what-if"),
        ("POST", "/household/plans/p/authorize"),
        ("POST", "/household/plans/p/observe-manual"),
        ("GET", "/household/history"),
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


async def test_home_never_infers_verified_allocation_from_silence() -> None:
    session = AsyncMock(spec=AsyncSession)
    session.execute.return_value = MagicMock()
    session.execute.return_value.scalar_one_or_none.return_value = None
    result = await get_home_next_move(session, "scope")
    assert result["category"] == "DATA_GAP" and result["on_target"] is None


async def test_foreign_unknown_order_does_not_displace_own_open_ticket(db: AsyncSession) -> None:
    now = datetime.now(UTC)
    tickets = []
    for scope in ("own", "other"):
        db.add(Account(id=scope, scope=scope, name="A", type="TAXABLE"))
        tickets.append(
            Ticket(
                id=scope,
                scope=scope,
                instrument_id="asset",
                display_ticker="A",
                bound_price=10,
                stop_price=9,
                proposed_shares=1,
                idempotency_key="k",
                evidence_at=now - timedelta(minutes=1),
                evidence_expires_at=now + timedelta(minutes=1),
                expires_at=now + timedelta(minutes=1),
            )
        )
    db.add_all(tickets)
    await db.flush()
    for ticket in tickets:
        db.add(
            TicketLeg(
                id=ticket.id, ticket_id=ticket.id, account_id=ticket.scope, side="BUY", quantity=1
            )
        )
    await db.flush()
    for ticket in tickets:
        ticket.manifest_digest = "a" * 64
        if ticket.scope == "other":
            ticket.status = "GATEWAY_CLAIMED"
    await db.flush()
    db.add(OrderProjection(id="o", leg_id="other", status="UNKNOWN", updated_at=now))
    await db.flush()
    own = await get_home_next_move(db, "own")
    assert own["category"] == "ACTIONABLE_TRADE" and own["reference_id"] == "own"
    assert (await get_home_next_move(db, "other"))["category"] == "UNPROTECTED_POSITION"


async def test_risk_history_reads_only_dated_scope_observations(db: AsyncSession) -> None:
    now = datetime.now(UTC)
    for scope, minutes in [("foreign", 1), ("own", 0), ("own", 2)]:
        db.add(
            RiskSnapshot(
                id=f"s-{minutes}",
                scope=scope,
                equity_usd=100,
                household_equity_usd=100,
                risk_fraction="0.0025",
                as_of_utc=now - timedelta(minutes=minutes),
            )
        )
    await db.flush()
    history = await risk.list_risk_snapshots(User("owner", None, "own"), db)
    assert [row.id for row in history] == ["s-0", "s-2"]
    assert history[0].as_of_utc == now
