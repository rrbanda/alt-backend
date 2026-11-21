"""AR-002/004, BT1/BT3: fixture keys and in-memory Paper transport only."""

import asyncio
import json
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import rfc8785
from alembic import command
from alembic.config import Config
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.brokers import external_actions as broker
from app.config import settings
from app.models.account import Account
from app.models.external_actions import ExternalAttempt
from app.models.gate import TradingGate
from app.models.ticket import EnrolledSigner
from app.services import external_actions as svc


class PaperFixture:
    def __init__(self):
        self.native, self.asset = str(uuid4()), str(uuid4())
        self.order = None
        self.extra = []
        self.fills = [
            dict(
                id="buy",
                activity_type="FILL",
                side="buy",
                symbol="EX",
                order_id=str(uuid4()),
                qty="10",
                price="102",
                transaction_time=svc.now().isoformat(),
            )
        ]
        self.posts = 0

    async def read(self, path, params=None, **kw):
        at = svc.now()
        sold = sum(D(r["qty"]) for r in self.fills if r["side"] == "sell")
        if path == "/account":
            return dict(
                id=self.native,
                account_number="fixture",
                currency="USD",
                status="ACTIVE",
                trading_blocked=False,
                account_blocked=False,
                trade_suspended_by_user=False,
                cash=str(980 + sold * 100),
                equity="1980",
            )
        if path == "/assets/" + self.asset:
            return {
                "id": self.asset,
                "symbol": "EX",
                "class": "us_equity",
                "status": "active",
                "tradable": True,
            }
        if path == "/clock":
            return dict(
                is_open=True,
                timestamp=at.isoformat(),
                next_close=(at + timedelta(hours=1)).isoformat(),
            )
        if path == "/stocks/EX/quotes/latest":
            return dict(
                symbol="EX",
                quote=dict(
                    c=["R"],
                    bx="V",
                    ax="V",
                    bs=4,
                    **{"as": 2},
                    bp="99.99",
                    ap="100.01",
                    t=at.isoformat(),
                ),
            )
        if path == "/account/activities":
            return [
                dict(
                    id="funding",
                    activity_type="CSD",
                    currency="USD",
                    status="executed",
                    date=str(at.date()),
                    net_amount="2000",
                ),
                *self.fills,
            ]
        if path == "/positions":
            return (
                [
                    dict(
                        asset_id=self.asset,
                        symbol="EX",
                        qty=str(10 - sold),
                        current_price="100",
                        avg_entry_price="102",
                        side="long",
                        market_value=str((10 - sold) * 100),
                    )
                ]
                if sold < 10
                else []
            )
        if path == "/orders:by_client_order_id":
            if not self.order:
                raise ValueError("NO_ORDER_VISIBLE")
            assert params == dict(client_order_id=self.order["client_order_id"])
            return self.order
        if self.order and path == "/orders/" + self.order["id"]:
            return self.order
        if path == "/orders":
            visible = (
                [self.order] if self.order and self.order["status"] not in broker.TERMINAL else []
            )
            if visible and params["nested"] == "false":
                visible += self.order.get("legs", [])
            return visible + self.extra
        raise AssertionError(path)

    async def sample(self, t, *, lookup=False):
        return await broker.sample(t, lookup=lookup, read=self.read)

    def place(self, t):
        self.posts += 1
        w = broker.wire(t)
        self.order = w | dict(id=str(uuid4()), asset_id=self.asset, status="new", filled_qty="0")
        if t["kind"] == "OCO":
            self.order.update(
                limit_price=t["limit"],
                legs=[self.order | dict(id=str(uuid4()), type="stop", stop_price=t["stop"])],
            )

    def sell(self, qty):
        self.fills.append(
            dict(
                id=str(uuid4()),
                activity_type="FILL",
                side="sell",
                symbol="EX",
                order_id=self.order["id"],
                qty=str(qty),
                price="100",
                transaction_time=svc.now().isoformat(),
            )
        )
        count = int(self.order["filled_qty"]) + qty
        self.order.update(
            filled_qty=str(count),
            status="filled" if count == int(self.order["qty"]) else "partially_filled",
        )


@pytest.fixture
async def rig(engine, monkeypatch):
    b = PaperFixture()
    for k, v in dict(
        ENVIRONMENT="test",
        INSTALLATION_ID="external-fixture",
        OWNER_SUBJECT="fixture-owner",
        TRADING_MODE="PAPER",
        ALPACA_EXPECTED_ACCOUNT_NUMBER="fixture",
    ).items():
        monkeypatch.setattr(settings, k, v)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    key = Ed25519PrivateKey.generate()
    async with sessions.begin() as db:
        db.add(
            Account(
                id="desk",
                scope=settings.gate_scope,
                type="TAXABLE",
                name="fixture",
                provider="ALPACA",
                method="BROKER_READ",
                broker_account_ref=b.native,
            )
        )
        db.add(
            TradingGate(
                environment="test", installation_id=settings.INSTALLATION_ID, gate_status="FROZEN"
            )
        )
        db.add(
            EnrolledSigner(
                key_id="fixture",
                actor="fixture-owner",
                scope=settings.gate_scope,
                public_key_hex=key.public_key().public_bytes_raw().hex(),
                expires_at=svc.now() + timedelta(hours=1),
                revoked=False,
            )
        )
    return b, key, dict(sessions=sessions, sample=b.sample)


async def terms(b, opts, kind):
    return await svc.prepare(
        desk="desk",
        key_id="fixture",
        asset=b.asset,
        symbol="EX",
        kind=kind,
        units=4 if kind == "REDUCE" else 10,
        limit=None if kind == "STOP" else "115" if kind == "OCO" else "99",
        stop="95" if kind in {"STOP", "OCO"} else None,
        expires_at=(svc.now() + timedelta(minutes=1)).isoformat(),
        **opts,
    )


@pytest.mark.parametrize("kind", ["STOP", "OCO", "REDUCE", "CLOSE"])
async def test_exact_action_lifecycle(rig, monkeypatch, kind):
    b, key, opts = rig
    t = await terms(b, opts, kind)
    signature = key.sign(rfc8785.dumps(t)).hex()
    with pytest.raises(HTTPException):
        await svc.authorize(t | {"symbol": "OTHER"}, signature, **opts)
    refs = await asyncio.gather(*(svc.authorize(t, signature, **opts) for _ in range(2)))
    assert refs[0] == refs[1]
    ref = refs[0]
    t2 = t | dict(nonce=str(uuid4()))
    with pytest.raises(ValueError, match="ALREADY_RESERVED"):
        await svc.authorize(t2, key.sign(rfc8785.dumps(t2)).hex(), **opts)

    async def send(t, prewrite):
        await prewrite()
        async with opts["sessions"]() as db:
            assert await db.get(ExternalAttempt, ref)
        b.place(t)
        raise TimeoutError("post accepted but connection dropped")

    with pytest.raises(ValueError, match="NOT_RELEASED"):
        await svc.dispatch(ref, send=send, **opts)
    monkeypatch.setitem(
        broker.RELEASES,
        (broker.PROFILE, t["scope"], b.native, kind),
        svc.now() + timedelta(minutes=1),
    )
    await asyncio.gather(*(svc.dispatch(ref, send=send, **opts) for _ in range(2)))
    assert b.posts == 1
    assert (await svc.dispatch(ref, send=send, **opts))["state"] == "UNKNOWN"
    seen = await svc.reconcile(ref, **opts)
    assert seen["sold"] == 0
    if kind in {"STOP", "OCO"}:
        assert (seen["state"], seen["protected"], seen["riskUsd"]) == ("PROTECTED", 10, "70")
        assert (
            seen["unrealizedPnlUsd"],
            seen["markToStopDownsideUsd"],
            seen["entryToStopPnlUsd"],
        ) == ("-20", "50", "-70")
        assert (seen["remainingAggregateRiskUsd"], seen["fullRiskEntryUsd"]) == ("-30.40", "9.900")
    else:
        assert (seen["state"], seen["protected"], seen["riskUsd"]) == ("WORKING", 0, "1000")
    b.extra = [dict(id=str(uuid4()), asset_id=b.asset, symbol="EX")]
    unknown = await svc.reconcile(ref, **opts)
    assert (unknown["state"], unknown["protected"]) == ("UNKNOWN", 0)
    b.extra = []
    if kind == "OCO":
        b.order["legs"][0]["stop_price"] = "96"
        assert (await svc.reconcile(ref, **opts))["state"] == "UNKNOWN"
        b.order["legs"][0]["stop_price"] = "95"
    if kind in {"REDUCE", "CLOSE"}:
        b.sell(2)
        state = await svc.reconcile(ref, **opts)
        assert (state["state"], state["sold"], state["riskUsd"]) == ("PARTIAL", 2, "800")
        b.sell(t["units"] - 2)
    else:
        b.order["status"] = "canceled"
        for leg in b.order.get("legs", []):
            leg["status"] = "canceled"
    state = await svc.reconcile(ref, **opts)
    assert state["state"] == "TERMINAL" and state["protected"] == 0
    assert state["riskUsd"] == {"CLOSE": "0", "REDUCE": "600"}.get(kind, "1000")
    assert (await svc.dispatch(ref, send=send, **opts)) == state and b.posts == 1
    assert (await svc.status(ref, sessions=opts["sessions"]))["history"][0]["state"] == "AUTHORIZED"


async def test_expiry_competing_orders_and_wrong_scope(rig, monkeypatch):
    b, key, opts = rig
    t = await terms(b, opts, "REDUCE")

    def sign(x):
        return key.sign(rfc8785.dumps(x)).hex()

    b.extra = [dict(id=str(uuid4()), asset_id=b.asset, symbol="EX")]
    with pytest.raises(ValueError, match="ORDERS_CHANGED"):
        await svc.authorize(t, sign(t), **opts)
    b.extra = []
    for edit in (
        {"scope": "live:other"},
        {"native": str(uuid4())},
        {"owner": "other"},
        {"units": 10},
    ):
        with pytest.raises(ValueError):
            await svc.authorize(t | edit, sign(t | edit), **opts)
    stale = t | dict(
        validFrom=(svc.now() - timedelta(hours=2)).isoformat(),
        expiresAt=(svc.now() - timedelta(hours=1)).isoformat(),
    )
    with pytest.raises(ValueError, match="STALE"):
        await svc.authorize(stale, sign(stale), **opts)
    ref = await svc.authorize(t, sign(t), **opts)
    with pytest.raises(ValueError, match="NOT_EXPIRABLE"):
        await svc.expire(ref, sessions=opts["sessions"])
    await svc.expire(ref, sessions=opts["sessions"], clock=lambda: svc.now() + timedelta(hours=1))
    b.fills[0]["id"] = "corrected-buy"
    other = t | dict(nonce=str(uuid4()))
    with pytest.raises(ValueError, match="ORDERS_CHANGED"):
        await svc.authorize(other, sign(other), **opts)


async def test_isolated_http_partial_then_expired(rig, monkeypatch):
    b, key, opts = rig
    t = await terms(b, opts, "REDUCE")
    ref = await svc.authorize(t, key.sign(rfc8785.dumps(t)).hex(), **opts)
    monkeypatch.setitem(
        broker.RELEASES,
        (broker.PROFILE, t["scope"], b.native, "REDUCE"),
        svc.now() + timedelta(minutes=1),
    )
    monkeypatch.setattr(broker.postfill, "enabled", lambda: None)

    async def identity(native):
        assert native == b.native

    monkeypatch.setattr(broker.p, "identity", identity)
    client = httpx.AsyncClient

    async def transport(req):
        assert str(req.url) == "https://paper-api.alpaca.markets/v2/orders"
        assert req.method == "POST"
        assert json.loads(req.content) == dict(
            client_order_id="ext-" + ref[:44],
            extended_hours=False,
            limit_price="99",
            order_class="simple",
            qty="4",
            side="sell",
            symbol="EX",
            time_in_force="day",
            type="limit",
        )
        b.place(t)
        return httpx.Response(200, json={k: b.order[k] for k in ("id", "client_order_id")})

    monkeypatch.setattr(
        broker.httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(transport), **kw),
    )
    assert (await svc.dispatch(ref, **opts))["state"] == "ACKNOWLEDGED"
    order = b.order
    b.order = None
    assert (await svc.reconcile(ref, **opts))["state"] == "UNKNOWN"
    assert (await svc.dispatch(ref, **opts))["state"] == "UNKNOWN"
    b.order = order
    b.sell(1)
    assert (await svc.reconcile(ref, **opts))["riskUsd"] == "900"
    b.order["status"] = "expired"
    seen = await svc.reconcile(ref, **opts)
    assert (seen["state"], seen["sold"], seen["held"], b.posts) == ("TERMINAL", 1, 9, 1)


async def test_revocation_before_send_and_rejected_observation(rig, monkeypatch):
    b, key, opts = rig
    t = await terms(b, opts, "STOP")
    ref = await svc.authorize(t, key.sign(rfc8785.dumps(t)).hex(), **opts)
    monkeypatch.setitem(
        broker.RELEASES,
        (broker.PROFILE, t["scope"], b.native, "STOP"),
        svc.now() + timedelta(minutes=1),
    )
    async with opts["sessions"].begin() as db:
        (await db.get(EnrolledSigner, "fixture")).revoked = True
    with pytest.raises(HTTPException):
        await svc.dispatch(ref, **opts)
    async with opts["sessions"].begin() as db:
        assert await db.get(ExternalAttempt, ref) is None
        (await db.get(EnrolledSigner, "fixture")).revoked = False

    async def send(t, prewrite):
        await prewrite()
        b.place(t)
        b.order["status"] = "rejected"

    await svc.dispatch(ref, send=send, **opts)
    result = await svc.reconcile(ref, **opts)
    assert (result["statuses"], result["riskUsd"], result["sold"]) == (["rejected"], "1000", 0)


async def test_0042_upgrade_downgrade(engine):
    def roundtrip(cx):
        cfg = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
        cfg.attributes["connection"] = cx
        command.downgrade(cfg, "0041")
        command.upgrade(cfg, "0042")

    async with engine.begin() as cx:
        await cx.run_sync(roundtrip)


async def test_prewrite_market_close_or_stale_quote_never_posts(rig, monkeypatch):
    b, key, opts = rig
    t = await terms(b, opts, "OCO")
    ref = await svc.authorize(t, key.sign(rfc8785.dumps(t)).hex(), **opts)
    monkeypatch.setitem(
        broker.RELEASES,
        (broker.PROFILE, t["scope"], b.native, "OCO"),
        svc.now() + timedelta(minutes=1),
    )
    original = b.read

    async def read(path, *args, **kwargs):
        row = await original(path, *args, **kwargs)
        if path.endswith("quotes/latest"):
            row["quote"]["t"] = (svc.now() - timedelta(minutes=5)).isoformat()
        return row

    b.read = read
    with pytest.raises(ValueError, match="QUOTE_UNKNOWN"):
        await svc.dispatch(ref, **opts)
    b.read = original

    async def send(t, prewrite):
        async def closed(path, *args, **kwargs):
            row = await original(path, *args, **kwargs)
            if path == "/clock":
                row["is_open"] = False
            return row

        b.read = closed
        await prewrite()
        b.place(t)

    result = await svc.dispatch(ref, send=send, **opts)
    assert result["state"] == "UNKNOWN" and b.posts == 0
    assert (await svc.dispatch(ref, send=send, **opts)) == result and b.posts == 0
