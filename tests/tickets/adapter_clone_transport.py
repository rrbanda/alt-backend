"""HTTP boundary fixture for the network-none forward_clone_sessions rehearsal."""

import json
import tempfile
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import httpx
from sqlalchemy import select

from app.brokers import momentum_session as adapter
from app.config import settings
from app.models.momentum_worker import MomentumWrite
from app.research.alt_mom import ET, schedule
from app.services import incident_journal


async def publish_fixture(admin, batch):
    from datetime import timedelta

    from app.services import activations, momentum_archive, ranked_opening, session_scan

    root = Path(tempfile.mkdtemp())
    arc = momentum_archive.Archive(batch=batch, evidenceClass="TEST_FIXTURE", universeComplete=True)
    (root / f"{batch.session}.json").write_text(arc.model_dump_json())
    at = batch.decisionAt + timedelta(minutes=16)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at.astimezone(tz)

    # Fixture classification is enforced by the same archive reader as production.
    original = momentum_archive.selections_for

    def fixture_selections(day):
        with patch.object(settings, "ENVIRONMENT", "test"):
            return original(day)

    with (
        patch.object(momentum_archive, "selections_for", fixture_selections),
        patch.object(settings, "ALT_MOM_SCAN_ARCHIVE", str(root)),
        patch.object(session_scan, "datetime", Clock),
        patch.object(momentum_archive, "datetime", Clock),
    ):
        async with admin.begin() as db:
            assert await activations.process_one(db, at, only_version=session_scan.MOMENTUM)
            from app.models.strategy import DeskScan

            scan = await db.scalar(select(DeskScan).where(DeskScan.session == batch.session))
            assert scan.result["matched"] == 1 and scan.result["status"] == "COMPLETE"
        with patch.object(settings, "ENVIRONMENT", "test"):
            return ranked_opening.archive(batch.session, complete=True)


def earnings_fixture(now):
    root = Path(tempfile.mkdtemp())
    (root / "sources").mkdir()
    day = now.astimezone(ET).date()
    days = [d for d in schedule(day, day) if d >= day][:8]
    raw = json.dumps(
        dict(observedAt=now.isoformat(), unknown=[], symbols={str(d): [] for d in days})
    ).encode()
    ref = sha256(raw).hexdigest()
    (root / "sources" / ref).write_bytes(raw)
    (root / "earnings-latest.json").write_text(json.dumps({"digest": ref}))
    return str(root)


async def morning_quotes(body, now):
    from app.services import momentum_morning as morning

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    async def market(path, params=None, **kwargs):
        if path == "/clock":
            return dict(timestamp=now.isoformat(), is_open=True)
        r = next(r for r in body["ranked"] if path == f"/stocks/{r['symbol']}/quotes/latest")
        assert kwargs["market"] and params == {"feed": "iex"}
        return dict(
            symbol=r["symbol"],
            quote=dict(
                t=now.isoformat(),
                bs=1,
                bx="V",
                ax="V",
                c=["R"],
                bp=str(Decimal(r["limit"]) - Decimal(".01")),
                ap=r["limit"],
                **{"as": 1},
            ),
        )

    with (
        patch.object(settings, "ALT_MOM_SCAN_ARCHIVE", earnings_fixture(now)),
        patch.object(morning, "datetime", Clock),
        patch.object(morning.paper, "read", market),
    ):
        qs, skips = await morning.opening_observations(body)
        assert not skips
        return qs


def fixture_transport(p, current, exchange, snapshot, sent, sessions):
    assert settings.DATABASE_URL.endswith("@127.0.0.1/scenario")
    assert not settings.ALPACA_KEY_ID and not settings.ALPACA_SECRET_KEY
    assert not any(
        l.split()[1] == "00000000" for l in Path("/proc/net/route").read_text().splitlines()[1:]
    )
    clock = lambda: current()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock().astimezone(tz)

    adapter.datetime = Clock
    import sys

    from app import momentum_worker

    latch = momentum_worker.latch

    async def audited_latch(*args, **kwargs):
        if exc := sys.exception():
            print("fixture cycle caught:", type(exc).__name__, str(exc), flush=True)
        return await latch(*args, **kwargs)

    momentum_worker.latch = audited_latch
    root = Path(tempfile.mkdtemp())
    settings.PAPER_INCIDENT_DIR = str(root)
    incident_journal.provision(root, p["account"])

    async def read(path, params=None, **kwargs):
        now = clock()
        snap = snapshot(now)
        book = exchange()
        if path == "/account":
            return dict(
                id=p["account"],
                account_number=settings.ALPACA_EXPECTED_ACCOUNT_NUMBER,
                equity=snap["accountEquity"],
                cash=snap["bookedCash"],
                buying_power=snap["buyingPower"],
                status="ACTIVE",
                currency="USD",
                trading_blocked=False,
                account_blocked=False,
                trade_suspended_by_user=False,
            )
        if path == "/clock":
            return dict(
                timestamp=now.isoformat(),
                is_open=True,
                next_close=schedule(now.date(), now.date())[now.date()].isoformat(),
            )
        if path == "/positions":
            return snap["positions"] + (
                [dict(asset_id=p["asset"], qty="1", side="long")] if book["owned"] else []
            )
        if path == "/orders":
            return snap["orders"] + book.get("openRows", [])
        if path == "/assets/" + p["asset"]:
            return dict(
                id=p["asset"],
                symbol=p["symbol"],
                tradable=True,
                status="active",
                **{"class": "us_equity"},
            )
        if path == "/stocks/" + p["symbol"] + "/quotes/latest":
            return dict(
                symbol=p["symbol"],
                quote=dict(
                    t=now.isoformat(),
                    c=["R"],
                    ax="V",
                    bx="V",
                    bs=1,
                    bp=str(Decimal(p["limit"]) - Decimal(".01")),
                    ap=p["limit"],
                    **{"as": 1},
                ),
            )
        if path == "/orders:by_client_order_id":
            return book["orders"][params["client_order_id"]]
        if path.startswith("/orders/"):
            for parent in book["orders"].values():
                for row in [parent, *parent["legs"]]:
                    if row["id"] == path.split("/")[-1]:
                        return row
        if path == "/account/activities/FILL":
            return book["activities"]
        raise AssertionError(path)

    adapter.p.read = read
    client = httpx.AsyncClient

    async def receive(request):
        assert request.method == "POST" and str(request.url) == adapter.p.PAPER + "/v2/orders"
        cmd = json.loads(request.content)
        assert not sent and cmd == dict(
            symbol=p["symbol"],
            qty="1",
            client_order_id=cmd["client_order_id"],
            extended_hours=False,
            side="buy",
            type="limit",
            time_in_force="gtc",
            limit_price=p["limit"],
            order_class="bracket",
            take_profit=dict(limit_price=p["target"]),
            stop_loss=dict(stop_price=p["stop"]),
        )
        async with sessions() as db:
            assert (
                await db.scalar(
                    select(MomentumWrite.id).where(MomentumWrite.position_id == p["id"])
                )
                == cmd["client_order_id"]
            )
        sent.append(cmd["client_order_id"])
        raise httpx.ReadTimeout("isolated exchange accepted POST; ACK lost", request=request)

    actual_send = adapter.send

    async def send(plan, cmd, prewrite):
        with patch.object(
            adapter.httpx,
            "AsyncClient",
            lambda **kw: client(transport=httpx.MockTransport(receive), **kw),
        ):
            await actual_send(plan, cmd, prewrite)

    adapter.send = send
    settings.ALT_MOM_SCAN_ARCHIVE = earnings_fixture(clock())
    return adapter
