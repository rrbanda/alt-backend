"""AR-002/003, X1/X5/BT1. Real migrated DB; all economic data and keys are offline."""

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from secrets import token_hex
from time import time
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, HTTPException
from jose import jwt
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.brokers.fake import FakeBroker
from app.config import settings
from app.database import get_db
from app.models.order import OrderProjection, OrderWalEvent
from app.models.ticket import EnrolledSigner, Ticket, TicketLeg
from app.routers.tickets import router
from app.schemas.tickets import AuthorizeIn, RevisionIn
from app.services import ticket_service as service
from app.services.dispatch_service import dispatch_intent

SCOPE = "test:offline"
MANUAL = RevisionIn.model_validate({"expectedRevision": 1})


def reason(exc: HTTPException) -> str:
    detail: Any = exc.detail
    assert isinstance(detail, dict) and isinstance(detail["error"], str)
    return str(detail["error"])


@pytest.fixture
async def grant(db: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> AuthorizeIn:
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "INSTALLATION_ID", "offline")
    for stmt in (
        """INSERT INTO trading_gates(environment,installation_id,gate_status)
           VALUES ('test','offline','OPEN')""",
        """INSERT INTO accounts(id,scope,type,name,sync_status,broker_account_ref)
           VALUES ('a',:s,'IRA_ROTH','Fixture','SYNCED','offline:a')""",
        """INSERT INTO mandates(id,scope,revision,targets,drift_threshold_pct,
           confirmed_at,confirmed_by)
           VALUES ('m',:s,1,'{}',5,now(),'owner')""",
        """INSERT INTO book_snapshots(id,scope,account_id,source_id,file_digest,snapshot_type,
           as_of_utc,received_utc,effective_utc,matched)
           VALUES ('b',:s,'a','fixture','digest','FULL',now(),now(),now(),true)""",
        """INSERT INTO risk_snapshots(id,scope,equity_usd,household_equity_usd,
           risk_fraction,as_of_utc)
           VALUES ('r',:s,10000,10000,0.005,now())""",
        """INSERT INTO strategies(id,name,version,status)
           VALUES ('s','fixture','v1','PAPER_ELIGIBLE')""",
        """INSERT INTO scan_runs(id,strategy_id,scope,status,started_at,completed_at)
           VALUES ('scan','s',:s,'COMPLETED',now(),now())""",
        """INSERT INTO signals(id,scan_run_id,instrument_id,display_ticker,sue,
           entry_reference_price,stop_price,proposed_bound,session_window,eligibility_status)
           VALUES ('signal','scan','fixture','XYZ',1,20,18.25,20.075,'fixture','ELIGIBLE')""",
    ):
        await db.execute(text(stmt), {"s": SCOPE})
    now = datetime.now(UTC)
    end = now + timedelta(minutes=1)
    t = Ticket(
        id="ticket",
        scope=SCOPE,
        signal_id="signal",
        strategy_version="v1",
        instrument_id="fixture",
        display_ticker="XYZ",
        bound_price=Decimal("20.075"),
        stop_price=Decimal("18.25"),
        proposed_shares=Decimal(2),
        idempotency_key="prepare",
        snapshot_revision="b",
        risk_snapshot_id="r",
        mandate_revision=1,
        source_revision="scan",
        policy_version="offline",
        mode="TEST",
        evidence_at=now - timedelta(seconds=5),
        expires_at=end,
        evidence_expires_at=end,
        entry_tif="DAY",
        stop_tif="GTC",
    )
    db.add(t)
    await db.flush()
    leg = TicketLeg(
        id="leg",
        account_id="a",
        ticket_id=t.id,
        side="BUY",
        quantity=Decimal(2),
        broker_account_ref="offline:a",
    )
    db.add(leg)
    await db.flush()
    await db.execute(
        text("""INSERT INTO reservations(id,scope,ticket_id,leg_id,account_id,sector,
        reserved_shares,reserved_usd) VALUES ('res',:s,'ticket','leg','a','fixture',2,40.150)"""),
        {"s": SCOPE},
    )
    manifest = service.canonical_manifest(t, [leg])
    payload = json.loads(manifest)
    assert (payload["limit"], payload["stop"], payload["legs"][0]["units"]) == (
        "20.075",
        "18.25",
        "2",
    )
    t.manifest_digest = sha256(manifest).hexdigest()
    key = Ed25519PrivateKey.generate()
    db.add(
        EnrolledSigner(
            key_id="k",
            scope=SCOPE,
            actor="owner",
            expires_at=end,
            revoked=False,
            public_key_hex=key.public_key().public_bytes_raw().hex(),
        )
    )
    await db.commit()
    return AuthorizeIn.model_validate(
        {
            "expectedRevision": 1,
            "grantKind": "TEST_SIGNATURE",
            "enrolledKeyId": "k",
            "signatureHex": key.sign(manifest).hex(),
            "manifestDigest": t.manifest_digest,
        }
    )


async def test_exclusive_claim(engine: AsyncEngine, db: AsyncSession, grant: AuthorizeIn) -> None:
    factory = async_sessionmaker(engine)

    async def run(command: AuthorizeIn | RevisionIn, key: str) -> str:
        try:
            async with factory.begin() as session:
                return (await service.claim(session, "ticket", SCOPE, "owner", key, command)).status
        except HTTPException as exc:
            assert exc.status_code == 409
            return "CONFLICT"

    results = await asyncio.gather(run(MANUAL, "m"), run(grant, "g"))
    assert "CONFLICT" in results and results.count("CONFLICT") == 1
    intent_count = await db.scalar(text("SELECT count(*) FROM order_wal_events"))
    assert intent_count == (1 if "AUTHORIZED" in results else 0)
    assert await db.scalar(text("SELECT count(*) FROM ticket_claims")) == 1


async def test_manual_replay_after_clearance(db: AsyncSession, grant: AuthorizeIn) -> None:
    original = await service.claim(db, "ticket", SCOPE, "owner", "k", MANUAL)
    await service.transition(db, "ticket", SCOPE, "owner", 1, "PENDING_CLEARANCE", {})
    await db.commit()
    assert await service.claim(db, "ticket", SCOPE, "owner", "k", MANUAL) == original
    for key in ("k", "other"):
        with pytest.raises(HTTPException) as err:
            await service.claim(db, "ticket", SCOPE, "owner", key, grant)
        assert err.value.status_code == 409
    assert await db.scalar(text("SELECT count(*) FROM order_wal_events")) == 0


@pytest.mark.parametrize("lose_ack", [False, True])
async def test_concurrent_dispatch(
    db: AsyncSession, engine: AsyncEngine, grant: AuthorizeIn, lose_ack: bool
) -> None:
    broker = FakeBroker(lose_ack=lose_ack)
    sessions = async_sessionmaker(engine)
    await service.claim(db, "ticket", SCOPE, "owner", "k", grant)
    # The worker cannot see the uncommitted claim. Use a plain reader here:
    # a dispatch worker obtaining FOR UPDATE would wait for the gate lock.
    async with sessions() as reader:
        assert await reader.scalar(select(OrderProjection.id)) is None
    await db.rollback()
    await dispatch_intent("leg", broker, SCOPE, sessions=sessions)
    assert not broker.calls
    await service.claim(db, "ticket", SCOPE, "owner", "k", grant)
    await db.commit()
    await asyncio.gather(
        *(dispatch_intent("leg", broker, SCOPE, sessions=sessions) for _ in range(4))
    )
    assert len(broker.calls) == 1
    order = broker.calls[0]
    assert (
        order.side,
        order.entry_tif,
        order.stop_tif,
        order.stop_price,
        order.limit_price,
        order.quantity,
        order.broker_account_ref,
    ) == ("BUY", "DAY", "GTC", Decimal("18.25"), Decimal("20.075"), Decimal(2), "offline:a")
    events = list(await db.scalars(select(OrderWalEvent.event_type).order_by(OrderWalEvent.id)))
    assert events == ["INTENT", "DISPATCH_STARTED", "UNKNOWN" if lose_ack else "ACK"]
    proj = await db.scalar(select(OrderProjection))
    assert proj and proj.status == ("UNKNOWN" if lose_ack else "ACKNOWLEDGED")
    assert proj.confirmed_quantity == 0 and proj.protection_status is None


@pytest.mark.parametrize(
    ("mutation", "error"),
    [
        ("UPDATE accounts SET scope='other'", "TICKET_NOT_FOUND"),
        ("UPDATE accounts SET type='PLAN_401K'", "EVIDENCE_OR_RESERVATION_CHANGED"),
        ("UPDATE accounts SET broker_account_ref='replaced'", "EVIDENCE_OR_RESERVATION_CHANGED"),
        ("UPDATE reservations SET status='RELEASED'", "EVIDENCE_OR_RESERVATION_CHANGED"),
        ("UPDATE trading_gates SET gate_status='FROZEN'", "TRADING_GATE_CLOSED"),
        ("UPDATE mandates SET revision=2", "EVIDENCE_OR_RESERVATION_CHANGED"),
        ("UPDATE ticket_signers SET revoked=true", "SIGNER_NOT_ENROLLED"),
        (
            "UPDATE book_snapshots SET as_of_utc=now()-interval '1 day'",
            "EVIDENCE_OR_RESERVATION_CHANGED",
        ),
    ],
)
async def test_authority_rechecked_for_dispatch(
    db: AsyncSession, engine: AsyncEngine, grant: AuthorizeIn, mutation: str, error: str
) -> None:
    await service.claim(db, "ticket", SCOPE, "owner", "k", grant)
    await db.execute(text(mutation))
    await db.commit()
    broker = FakeBroker()
    with pytest.raises(HTTPException) as err:
        await dispatch_intent("leg", broker, SCOPE, sessions=async_sessionmaker(engine))
    assert reason(err.value) == error
    assert not broker.calls
    assert list(await db.scalars(select(OrderWalEvent.event_type))) == ["INTENT"]


async def test_signer_revision_mode_and_digest(
    db: AsyncSession, grant: AuthorizeIn, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad_grants: list[tuple[dict[str, Any], str]] = [
        ({"signature_hex": "00" * 64}, "INVALID_SIGNATURE"),
        ({"manifest_digest": "00" * 32}, "GRANT_MISMATCH"),
        ({"expected_revision": 2}, "REVISION_CONFLICT"),
        ({"grant_kind": "LIVE_SIGNATURE"}, "GRANT_MISMATCH"),
    ]
    for update, error in bad_grants:
        with pytest.raises(HTTPException) as err:
            await service.claim(
                db, "ticket", SCOPE, "owner", "key", grant.model_copy(update=update)
            )
        assert reason(err.value) == error
    with pytest.raises(HTTPException) as err:
        await service.claim(db, "ticket", SCOPE, "other", "key", grant)
    assert reason(err.value) == "SIGNER_NOT_ENROLLED"
    monkeypatch.setattr(settings, "TRADING_MODE", "LIVE")
    with pytest.raises(HTTPException) as err:
        await service.claim(db, "ticket", SCOPE, "owner", "key", grant)
    assert reason(err.value) == "EXECUTION_PROFILE_UNQUALIFIED"
    assert await db.scalar(text("SELECT count(*) FROM ticket_claims")) == 0


async def test_wrong_scope_and_frozen_terms(db: AsyncSession, grant: AuthorizeIn) -> None:
    with pytest.raises(HTTPException) as err:
        await service.get_ticket(db, "ticket", "test:elsewhere")
    assert err.value.status_code == 404
    for mutation in (
        "UPDATE tickets SET stop_tif='DAY'",
        "UPDATE ticket_legs SET quantity=3",
    ):
        with pytest.raises(DBAPIError, match="frozen"):
            async with db.begin_nested():
                await db.execute(text(mutation))


async def test_unqualified_adapter_and_failed_commit(
    engine: AsyncEngine, db: AsyncSession, grant: AuthorizeIn
) -> None:
    class Unqualified(FakeBroker):
        pass

    await service.claim(db, "ticket", SCOPE, "owner", "command", grant)
    # Deferred constraint fails at COMMIT, after both dispatch writes have flushed.
    await db.execute(
        text("""CREATE FUNCTION fixture_commit_failure() RETURNS trigger
      LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'offline commit failure'; END; $$""")
    )
    await db.execute(
        text("""CREATE CONSTRAINT TRIGGER fixture_commit_failure
      AFTER INSERT ON order_wal_events DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
      WHEN (NEW.event_type='DISPATCH_STARTED') EXECUTE FUNCTION fixture_commit_failure()""")
    )
    await db.commit()
    sessions = async_sessionmaker(engine)
    other = Unqualified()
    with pytest.raises(HTTPException) as err:
        await dispatch_intent("leg", other, SCOPE, sessions=sessions)
    assert reason(err.value) == "ADAPTER_UNQUALIFIED" and not other.calls
    probe = FakeBroker()
    with pytest.raises(DBAPIError, match="offline commit failure"):
        await dispatch_intent("leg", probe, SCOPE, sessions=sessions)
    assert not probe.calls
    assert list(await db.scalars(select(OrderWalEvent.event_type))) == ["INTENT"]


async def test_http_owner_authorization_and_replay(
    engine: AsyncEngine, grant: AuthorizeIn, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = token_hex(32)
    monkeypatch.setattr(settings, "NEXTAUTH_SECRET", secret)
    monkeypatch.setattr(settings, "OWNER_SUBJECT", "owner")
    monkeypatch.setattr(settings, "DESK_ISSUER", "offline-desk")
    monkeypatch.setattr(settings, "DESK_AUDIENCE", "offline-backend")
    issued = int(time())
    token = jwt.encode(
        {
            "sub": "owner",
            "scope": SCOPE,
            "mode": "PAPER",
            "iat": issued,
            "exp": issued + 60,
            "aud": "offline-backend",
            "iss": "offline-desk",
        },
        secret,
        algorithm="HS256",
    )
    app = FastAPI()
    app.include_router(router)

    async def database() -> AsyncIterator[AsyncSession]:
        async with async_sessionmaker(engine)() as session:
            yield session

    app.dependency_overrides[get_db] = database
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture"
    ) as client:
        headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": "command"}
        body = grant.model_dump(by_alias=True)
        path = "/tickets/ticket/authorize"
        assert (await client.post(path, json=body)).status_code == 401
        assert (
            await client.post(path, headers=headers, json={**body, "signer": "owner"})
        ).status_code == 422
        result = await client.post(path, headers=headers, json=body)
        assert result.status_code == 202 and result.json() == {
            "operationId":"ticket","resourceId":"ticket","revision":1,"state":"PENDING",
            "receiptUrl":"/api/v1/tickets/ticket/receipt"}
        assert (await client.post(path, headers=headers, json=body)).json() == result.json()
        receipt = await client.get("/tickets/ticket/receipt", headers=headers)
        assert receipt.json()["state"] == "PENDING"
        assert receipt.json()["evidenceKind"] == "LOCAL_DISPATCH_INTENT"
        assert receipt.json()["verifiedFilledUnits"] is None
