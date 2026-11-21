"""Probe gateway acceptance: real migrated ledger, offline provider boundary."""

import asyncio
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.brokers import paper_probe as probe
from app.config import TradingMode, settings


@pytest.fixture
def approved(monkeypatch):
    key = Ed25519PrivateKey.generate()
    for name, value in dict(
        ENVIRONMENT="paper",
        INSTALLATION_ID="paper-probe-fixture",
        TRADING_MODE=TradingMode.PAPER,
        BOT_MODE="DISABLED",
        ALPACA_KEY_ID="offline",
        ALPACA_SECRET_KEY="offline",
        ALPACA_EXPECTED_ACCOUNT_NUMBER="offline",
        PAPER_PROBE_SIGNER_PUBLIC_KEY=key.public_key().public_bytes_raw().hex(),
        PAPER_PROBE_MAX_USD=100,
    ).items():
        monkeypatch.setattr(settings, name, value)
    now = int(datetime.now(UTC).timestamp())
    return key, probe.Terms(
        profile="ALPACA_PAPER_CONFORMANCE_V1",
        scope=settings.gate_scope,
        account=str(uuid4()),
        asset=str(uuid4()),
        symbol="EX",
        clientOrderId="probe-" + uuid4().hex,
        side="buy",
        quantity="1",
        orderType="limit",
        tif="day",
        protection="NONE",
        limitUsd="10.00",
        issuedAt=now,
        expiresAt=now + 90,
    )


async def test_signed_terms_only_and_lost_ack_is_not_retried(engine, approved, monkeypatch):
    key, t = approved
    signature = key.sign(t.canonical()).hex()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    preflight = AsyncMock(return_value=(t.account, t.asset))
    monkeypatch.setattr(probe, "preflight", preflight)
    with pytest.raises(InvalidSignature):
        await probe.submit(t.model_copy(update={"limitUsd": "9.99"}), signature, sessions=sessions)
    preflight.assert_not_called()
    calls = []

    async def lost_ack(terms):
        async with sessions() as db:
            assert (await db.scalar(select(probe.Claim.client_ref))) == terms.clientOrderId
        calls.append(terms)
        raise httpx.ReadTimeout("offline timeout")

    monkeypatch.setattr(probe, "send_once", lost_ack)
    results = await asyncio.gather(
        *[probe.submit(t, signature, sessions=sessions) for _ in range(2)], return_exceptions=True
    )
    assert len(calls) == 1 and sum(isinstance(r, ValueError) for r in results) == 1
    assert [r for r in results if isinstance(r, dict)][0]["state"] == "UNKNOWN"
    # Another process cannot use a different ID to reclaim the same experiment.
    replacement = t.model_copy(update={"clientOrderId": "probe-" + uuid4().hex})
    with pytest.raises(ValueError, match="already claimed"):
        await probe.submit(replacement, key.sign(replacement.canonical()).hex(), sessions=sessions)
    monkeypatch.setattr(probe.paper, "identity", AsyncMock(return_value=t.account))
    remote = dict(
        asset_id=t.asset,
        symbol=t.symbol,
        client_order_id=t.clientOrderId,
        side="buy",
        type="limit",
        time_in_force="day",
        qty="1",
        limit_price="10",
        id=str(uuid4()),
        status="new",
        filled_qty="0",
        extended_hours=False,
        order_class="simple",
        legs=None,
    )
    read = AsyncMock(return_value=remote)
    monkeypatch.setattr(probe.paper, "read", read)
    result = await probe.reconcile(sessions=sessions)
    assert result["brokerOrderId"] == remote["id"] and result["reportedFilledUnits"] == "0"
    read.assert_awaited_once_with(
        "/orders:by_client_order_id", {"client_order_id": t.clientOrderId}
    )
    assert len(calls) == 1


async def test_disabled_or_live_configuration_cannot_send(approved, monkeypatch):
    key, t = approved
    network = AsyncMock()
    monkeypatch.setattr(probe, "preflight", network)
    monkeypatch.setattr(settings, "PAPER_PROBE_MAX_USD", 0)
    with pytest.raises(ValueError):
        await probe.submit(t, key.sign(t.canonical()).hex())
    monkeypatch.setattr(settings, "ENVIRONMENT", "live")
    with pytest.raises(probe.HTTPException):
        await probe.submit(t, key.sign(t.canonical()).hex())
    network.assert_not_called()


async def test_desk_order_api_signed_submission_hits_native_endpoint_once(
    engine, approved, monkeypatch
):
    from app.auth import User, require_auth
    from app.database import get_db
    from app.main import create_app

    key, t = approved
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def database():
        async with factory() as session:
            yield session
            await session.commit()

    app = create_app()
    app.dependency_overrides[get_db] = database
    app.dependency_overrides[require_auth] = lambda: User("owner", None, settings.gate_scope)
    calls = []
    native = str(uuid4())

    def alpaca(request):
        assert (
            request.method == "POST"
            and str(request.url) == "https://paper-api.alpaca.markets/v2/orders"
        )
        body = json.loads(request.content)
        assert body == dict(
            symbol="EX",
            qty="1",
            side="buy",
            type="limit",
            time_in_force="day",
            limit_price="10.00",
            order_class="simple",
            client_order_id=t.clientOrderId,
            extended_hours=False,
        )
        calls.append(body)
        return httpx.Response(
            200, json=body | dict(id=native, status="new", filled_qty="0", asset_id=t.asset)
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        probe.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(alpaca), **kw)
    )
    monkeypatch.setattr(probe, "prepare", AsyncMock(return_value=t))
    monkeypatch.setattr(probe, "preflight", AsyncMock(return_value=(t.account, t.asset)))
    submit = probe.submit

    async def bound(terms, sig):
        return await submit(terms, sig, sessions=factory)

    monkeypatch.setattr(probe, "submit", bound)
    async with client(
        transport=httpx.ASGITransport(app=app), base_url="http://test/api/v1/paper-orders/"
    ) as desk:
        p = await desk.post(
            "preview",
            json={"symbol": "EX", "limitUsd": "10.00"},
            headers={"Idempotency-Key": "one"},
        )
        assert p.status_code == 200
        manifest = p.json()["canonicalManifest"].encode()
        cmd = dict(previewKey="one", signatureHex=key.sign(manifest).hex())
        headers = {"Idempotency-Key": p.json()["clientOrderId"]}
        assert (
            await desk.post("submit", json=cmd | {"signatureHex": "00" * 64}, headers=headers)
        ).status_code == 403
        ack = await desk.post("submit", json=cmd, headers=headers)
        assert ack.status_code == 200 and ack.json()["brokerOrderId"] == native
        assert ack.json()["reportedFilledUnits"] == "0"
        assert (await desk.post("submit", json=cmd, headers=headers)).status_code == 409
        assert len(calls) == 1
