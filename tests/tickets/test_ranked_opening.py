import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app import momentum_worker as worker
from app.auth import User
from app.brokers import momentum_updates
from app.config import settings
from app.models.mandate import Mandate
from app.models.momentum_worker import MomentumRunPosition as Position
from app.models.ranked_opening import RankedOpening
from app.models.risk import RiskSnapshot
from app.models.strategy import ActivationRun, DeskScan, StrategyActivation
from app.models.ticket import EnrolledSigner
from app.research import alt_mom as m
from app.services import bracket_certification as cert
from app.services import equity_candidate, momentum_pnl
from app.services import momentum_morning as morning
from app.services import ranked_opening as auth
from app.services.momentum_risk import POLICY
from tests.research.test_alt_mom import batch


@pytest.mark.parametrize(
    "fault",
    [
        "ok",
        "revoke",
        "tamper_signature",
        "late",
        "stale",
        "substitute",
        "grow",
        "unknown",
        "no_capability",
        "existing_bracket_preparation",
        "existing_bracket_no_e04",
        "existing_bracket_mandate_changed",
        "existing_bracket_wrong_key",
        "existing_bracket_gate_opened",
        "existing_bracket_wrong_account",
        "execute_bracket",
        "execute_bracket_revoked_cert",
        "execute_bracket_stale_mark",
        "execute_bracket_no_fees",
        "execute_bracket_reconnect",
        "execute_bracket_lost_ack",
    ],
)
async def test_ranked_opening_to_gateway(engine, monkeypatch, tmp_path, fault):
    for name, value in dict(
        INSTALLATION_ID="ranked-test",
        ENVIRONMENT="test",
        OWNER_SUBJECT="owner",
        ALT_MOM_SCAN_ARCHIVE=str(tmp_path),
    ).items():
        monkeypatch.setattr(settings, name, value)
    user = User("owner", None, settings.gate_scope)
    scope = user.scope
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    owner, server = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    path = tmp_path / "test.pem"
    path.write_bytes(
        server.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    path.chmod(0o600)
    monkeypatch.setattr(settings, "MOMENTUM_PAPER_SIGNING_FILE", str(path))
    monkeypatch.setattr(
        settings, "MOMENTUM_PAPER_VERIFY_KEY", server.public_key().public_bytes_raw().hex()
    )
    b = batch()
    scan = m.scan(b)
    prior = b.decisionAt + timedelta(minutes=30)
    at = datetime(2026, 11, 23, 9, 45, tzinfo=m.ET)
    now = at + timedelta(seconds=1)
    native = str(uuid4())
    bracket = fault.startswith("existing_bracket_")
    execution = fault.startswith("execute_bracket")
    candidate = "1" * 64
    if execution:
        monkeypatch.setitem(worker.RELEASES, (scope, native, cert.EXECUTION), "fixture-e04-exec")
        monkeypatch.setitem(
            equity_candidate.RELEASES,
            (scope, "a", native),
            equity_candidate.Release(
                candidate, tmp_path / "fixture", "fixture-review", prior, at + timedelta(days=40)
            ),
        )
        monkeypatch.setattr(momentum_updates, "updates", momentum_updates.Wakeups())
        momentum_updates.updates.changed(True, native)
    # Synthetic procedure fixtures only. Nothing is enrolled outside the disposable DB.
    if bracket and fault != "existing_bracket_no_e04":
        monkeypatch.setitem(worker.RELEASES, (scope, native, auth.EXISTING_BRACKET), "fixture-e04")
    monkeypatch.setitem(worker.RELEASES, (scope, native, "PER_FILL"), "offline-procedure")
    (tmp_path / f"{b.session}.json").write_text(
        json.dumps(
            dict(
                evidenceClass="TEST_FIXTURE", universeComplete=True, batch=b.model_dump(mode="json")
            )
        )
    )
    async with sessions.begin() as db:
        await db.execute(
            text("""insert into accounts(
                id,scope,type,name,sync_status,method,provider,broker_account_ref)
            values('a',:s,'TAXABLE','fixture','SYNCED','BROKER_READ','ALPACA',:n)"""),
            dict(s=scope, n=native),
        )
        await db.execute(
            text(
                "insert into trading_gates(environment,installation_id,gate_status) "
                "values('test','ranked-test',:status)"
            ),
            {"status": "FROZEN" if bracket else "OPEN"},
        )
        db.add(
            StrategyActivation(
                id="act",
                scope=scope,
                actor=user.id,
                account_id="a",
                mode="PAPER",
                active=True,
                version=auth.VERSION,
                revision=1,
                next_check=at,
            )
        )
        db.add(
            DeskScan(
                id="scan",
                scope=scope,
                mode="PAPER",
                session=b.session,
                created=b.decisionAt,
                result={},
                evidence={},
                selections=[dict(signalId=r["signalId"]) for r in scan["ranked"]],
            )
        )
        db.add(
            EnrolledSigner(
                key_id="human",
                actor=user.id,
                scope=scope,
                expires_at=datetime.now(UTC) + timedelta(days=100),
                public_key_hex=owner.public_key().public_bytes_raw().hex(),
            )
        )
        db.add(
            Mandate(
                id="m",
                scope=scope,
                revision=1,
                targets="{}",
                drift_threshold_pct=D(5),
                confirmed_at=prior,
                confirmed_by=user.id,
                desk_terms=dict(
                    accountIds=["a"],
                    cashReserveUsd="100",
                    **(
                        {
                            "momentumOpeningProcedure": {
                                "procedure": cert.EXECUTION if execution else auth.EXISTING_BRACKET,
                                **({"riskCertification": candidate} if execution else {}),
                                "desk": "a",
                                "nativeAccount": (
                                    str(uuid4())
                                    if fault == "existing_bracket_wrong_account"
                                    else native
                                ),
                            }
                        }
                        if bracket or execution
                        else {}
                    ),
                    dayInstrumentTerms={
                        s.assetId: dict(
                            sector="TECH",
                            sectorRef="fixture",
                            feeRef="fixture",
                            feeUsd="1",
                            tickUsd=".01",
                        )
                        for s in b.securities
                    },
                ),
            )
        )
        db.add(
            RiskSnapshot(
                id="r",
                scope=scope,
                as_of_utc=at,
                equity_usd=25000,
                household_equity_usd=25000,
                risk_fraction=D(".005"),
                funded_account_id="a",
                gross_exposure_usd=0,
                momentum_marks=dict(
                    startingEquity="25000",
                    priorCloseEquity="25000",
                    peakEquity="25000",
                    drawdownLatched=False,
                    heldAssets=[],
                    openStopRisk="0",
                    cashFlowAdjusted=True,
                    asOf=at.isoformat(),
                    sourceRef="fixture",
                    **(
                        dict(
                            sourcePolicy=POLICY,
                            eligible=True,
                            blockers=[],
                            dailyLossPaused=False,
                            equityCertificationRef="2" * 64
                            if fault.endswith("stale_mark")
                            else candidate,
                            orderDigest=auth.digest([]),
                        )
                        if execution
                        else {}
                    ),
                ),
            )
        )
        await db.flush()
        db.add(
            ActivationRun(
                id="run",
                activation_id="act",
                version=auth.VERSION,
                revision=1,
                session=b.session,
                observed=b.decisionAt,
                scan_id="scan",
                result={},
            )
        )
    limits = auth.Limits(
        maxOrderUsd="400",
        maxOrderRiskUsd="40",
        totalUsd="400",
        totalRiskUsd="60",
        maxPositions=1,
        maxSectorFraction=".35",
        maxShares=2,
    )
    if fault in {"existing_bracket_no_e04", "existing_bracket_wrong_account"}:
        # A legacy PER_FILL release is present; substitution would sign the wrong procedure.
        with pytest.raises(HTTPException) as exc:
            async with sessions.begin() as db:
                await auth.draft(db, user, "a", limits, clock=lambda: prior)
        assert exc.value.detail["error"] == (
            "MOM_PAPER_PROCEDURE_RELEASE_REQUIRED"
            if fault.endswith("no_e04")
            else "EXACT_EXISTING_BRACKET_MANDATE_REQUIRED"
        )
        return
    async with sessions.begin() as db:
        proposal = await auth.draft(db, user, "a", limits, clock=lambda: prior)
    gid = proposal["id"]
    sig = owner.sign(proposal["canonical"].encode()).hex()
    if fault == "existing_bracket_mandate_changed":
        async with sessions.begin() as db:
            (await db.get(Mandate, "m")).confirmed_by = "different-owner"
    if fault == "existing_bracket_gate_opened":
        async with sessions.begin() as db:
            await db.execute(text("update trading_gates set gate_status='OPEN'"))
    errors = {
        "existing_bracket_mandate_changed": "EXISTING_BRACKET_PREREQUISITES_CHANGED",
        "existing_bracket_wrong_key": "INVALID_SIGNATURE",
        "existing_bracket_gate_opened": "EXISTING_BRACKET_FROZEN_GATE_REQUIRED",
    }
    if fault in errors:
        if fault == "existing_bracket_wrong_key":
            sig = server.sign(proposal["canonical"].encode()).hex()
        with pytest.raises(HTTPException) as exc:
            async with sessions.begin() as db:
                await auth.approve(
                    db, user, "a", gid, proposal["digest"], "human", sig, clock=lambda: prior
                )
        assert exc.value.detail["error"] == errors[fault]
        async with sessions() as db:
            assert (await db.get(RankedOpening, gid)).approval is None
        return
    async with sessions.begin() as db:
        await auth.approve(
            db, user, "a", gid, proposal["digest"], "human", sig, clock=lambda: prior
        )
    with pytest.raises(HTTPException):
        async with sessions.begin() as db:
            await auth.approve(
                db, user, "a", gid, proposal["digest"], "human", sig, clock=lambda: prior
            )
    if bracket:
        from app.brokers import momentum_session

        async def forbidden_read(_):
            pytest.fail("preparation must not reach 09:45 observation or allocation")

        assert not await morning.one(sessions=sessions, clock=lambda: now, read=forbidden_read)
        async with sessions() as db:
            grant = await db.get(RankedOpening, gid)
            assert grant.state == "PREPARED_ONLY"
            assert grant.body["execution"] == grant.body["groupMode"] == auth.EXISTING_BRACKET
            assert grant.body["account"] == native
            assert grant.body["procedureTerms"]["externalHoldings"] == "NO_AUTHORITY"
            raw = auth.canonical(grant.body)
            server.public_key().verify(bytes.fromhex(grant.approval["serverSignature"]), raw)
            owner.public_key().verify(bytes.fromhex(grant.approval["ownerSignature"]), raw)
            assert not await auth.valid(db, grant, now, entry=False)
            assert (await db.scalars(select(Position))).all() == []
            assert await db.scalar(text("select gate_status from trading_gates")) == "FROZEN"
        with pytest.raises(ValueError, match="UNRELEASED_MOMENTUM_PROCEDURE"):
            await momentum_session.send(grant.body, {}, None)
        return
    qs = [
        m.OpeningQuote(
            assetId=s.assetId,
            asOf=at,
            receivedAt=now,
            validUntil=at + timedelta(seconds=8),
            bid="113.18",
            ask="113.20",
            tick=".01",
            sector="TECH",
            feeBound="1",
            sourceRef="fixture",
        )
        for s in b.securities
    ]

    async def read(body):
        return dict(
            account=dict(
                equity="25000",
                last_equity="25000",
                cash="25000",
                buying_power="25000",
                status="ACTIVE",
                currency="USD",
                trading_blocked=False,
                account_blocked=False,
                trade_suspended_by_user=False,
            ),
            native=native,
            orders=[],
            positions=[],
            start=at,
            end=now,
        ), qs

    if fault == "stale":
        qs = [q.model_copy(update=dict(validUntil=at)) for q in qs]
    if fault == "late":
        assert not await morning.one(
            sessions=sessions, clock=lambda: at + timedelta(days=1), read=read
        )
        return
    await asyncio.gather(
        *(morning.one(sessions=sessions, clock=lambda: now, read=read) for _ in range(2))
    )
    async with sessions() as db:
        g = await db.get(RankedOpening, gid)
        if fault == "execute_bracket_stale_mark":
            assert g.state == "BLOCKED" and g.result["reason"] == "RISK_CERTIFICATION_CHANGED"
            assert not (await db.scalars(select(Position))).all()
            return
        assert g.state == "ALLOCATED", g.result
        rows = (await db.scalars(select(Position))).all()
        if fault == "stale":
            assert rows == []
            return
        (pos,) = rows
        plan = pos.terms["plan"]
        assert plan["units"] == 2 and plan["symbol"] == "AA"
        ident = pos.id
        if fault in {"substitute", "grow"}:
            from types import SimpleNamespace

            fake = SimpleNamespace(
                id=pos.id,
                scope=scope,
                account_id="a",
                terms=pos.terms
                | dict(
                    plan=plan | ({"symbol": "OTHER"} if fault == "substitute" else {"units": 3})
                ),
            )
            assert not await auth.permitted_plan(db, fake, "ENTRY", now)
            return
    if fault == "revoke":
        async with sessions.begin() as db:
            (await db.get(RankedOpening, gid)).revoked = True
    if fault == "tamper_signature":
        monkeypatch.setattr(
            settings, "MOMENTUM_PAPER_VERIFY_KEY", owner.public_key().public_bytes_raw().hex()
        )
    if fault == "no_capability":
        monkeypatch.delitem(worker.RELEASES, (scope, native, "PER_FILL"))
    if fault.endswith("revoked_cert"):
        monkeypatch.delitem(equity_candidate.RELEASES, (scope, "a", native))

    wires = []
    if execution:
        from app.brokers import momentum_session as session_adapter

        async def fixture_identity(account):
            assert account == native

        def capture_wire(request):
            assert request.url.host == "paper-api.alpaca.markets"
            wires.append(
                (
                    request.method,
                    request.url.path,
                    json.loads(request.content) if request.content else None,
                )
            )
            return httpx.Response(200)

        class FixtureClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz)

        client_type = httpx.AsyncClient
        monkeypatch.setattr(session_adapter, "datetime", FixtureClock)
        monkeypatch.setattr(session_adapter.p, "identity", fixture_identity)
        monkeypatch.setattr(session_adapter.postfill, "enabled", lambda: None)
        monkeypatch.setattr(
            session_adapter.httpx,
            "AsyncClient",
            lambda **kw: client_type(transport=httpx.MockTransport(capture_wire), **kw),
        )

    class Fake:
        writes = []
        orders = {}
        activities = []

        async def sample(self, p, claims, t):
            if (
                fault.endswith("reconnect")
                and not self.writes
                and not getattr(self, "reconnected", False)
            ):
                self.reconnected = True
                momentum_updates.updates.changed(False)
                momentum_updates.updates.changed(True, native)
            if fault == "unknown":
                raise ValueError("UNKNOWN")
            return dict(
                sessionClose=m.schedule(t.date(), t.date())[t.date()],
                clockAt=t,
                isOpen=True,
                earningsDue=False,
                owned=sum(
                    int(f["qty"]) * (1 if f["side"] == "buy" else -1) for f in self.activities
                ),
                workingIds=[
                    o["id"]
                    for row in self.orders.values()
                    for o in [row, *row.get("legs", [])]
                    if o["status"] == "new"
                ],
                orders=self.orders.copy(),
                activities=self.activities.copy(),
                bid=D("113.18"),
                ask=D("113.20"),
                quoteUntil=at + timedelta(seconds=8),
            )

        async def send(self, p, c, prewrite):
            if execution:
                await session_adapter.send(p, c, prewrite)
            else:
                await prewrite()
            self.writes.append(c)
            if c["kind"] == "CANCEL_GROUP":
                r = self.orders[c["group"]]
                if not execution:
                    r["status"] = "canceled"
                else:
                    assert c["key"] == r["legs"][0]["id"]
                for child in r["legs"]:
                    child["status"] = "canceled"
                return
            side = "buy" if c["kind"] == "ENTRY" else "sell"
            wire = dict(
                id=str(uuid4()),
                client_order_id=c["id"],
                side=side,
                symbol=p["symbol"],
                asset_id=p["asset"],
                extended_hours=False,
                qty=str(c["qty"]),
                filled_qty="0",
                status="new",
            )
            if c["kind"] == "OCO":
                child = wire | dict(
                    id=str(uuid4()), type="stop", stop_price=p["stop"], time_in_force="gtc"
                )
                self.orders[c["id"]] = wire | dict(
                    type="limit",
                    order_class="oco",
                    time_in_force="gtc",
                    limit_price=p["target"],
                    legs=[child],
                )
            else:
                self.orders[c["id"]] = wire | dict(
                    type="limit" if side == "buy" else "market",
                    order_class="simple",
                    time_in_force="day",
                    limit_price=p["limit"],
                    status="filled",
                    filled_qty=wire["qty"],
                )
                self.activities.append(
                    dict(
                        id=str(uuid4()),
                        activity_type="FILL",
                        order_id=wire["id"],
                        symbol=p["symbol"],
                        side=side,
                        qty=wire["qty"],
                        price="113.20" if side == "buy" else "115.20",
                        transaction_time=now.isoformat(),
                    )
                )
                if execution and side == "buy":
                    row = self.orders[c["id"]]
                    row.update(
                        order_class="bracket",
                        time_in_force="gtc",
                        legs=[
                            wire
                            | dict(
                                id=str(uuid4()),
                                side="sell",
                                type="limit",
                                time_in_force="gtc",
                                limit_price=p["target"],
                            ),
                            wire
                            | dict(
                                id=str(uuid4()),
                                side="sell",
                                type="stop",
                                time_in_force="gtc",
                                stop_price=p["stop"],
                            ),
                        ],
                    )
                if execution and side == "sell" and not fault.endswith("no_fees"):
                    receipts = {
                        f["id"]: auth.digest(
                            [f["order_id"], f["qty"], f["price"], f["transaction_time"]]
                        )
                        for f in self.activities
                    }
                    monkeypatch.setitem(
                        momentum_pnl.FINAL_FEES,
                        (scope, "a", native, p["id"], auth.digest(receipts)),
                        momentum_pnl.FinalFees("fixture-statement", D(".15")),
                    )
                if fault.endswith("lost_ack"):
                    momentum_updates.updates.changed(False)
                    raise httpx.ReadTimeout("fixture: connection lost after acceptance")

    tr = Fake()
    await worker.cycle(ident, sessions=sessions, transport=tr, clock=lambda: now)
    if fault.endswith("lost_ack"):
        assert len(wires) == 1
        momentum_updates.updates.changed(True, native)
        await worker.cycle(ident, sessions=sessions, transport=tr, clock=lambda: now)
        async with sessions() as db:
            recovered = await db.get(Position, ident)
            assert recovered.state == "PROTECTED"
            assert recovered.observation["protected"] == 2
            assert len(next(iter(recovered.observation["nativeChildren"].values()))) == 2
            assert await db.scalar(text("select gate_status from trading_gates")) == "FROZEN"
        assert len(wires) == 1
        return
    if fault.endswith("reconnect"):
        assert not tr.writes
        async with sessions() as db:
            assert (await db.get(Position, ident)).state == "RECONCILE"
        return
    await worker.cycle(ident, sessions=sessions, transport=tr, clock=lambda: now)
    if fault not in {"ok", "execute_bracket", "execute_bracket_no_fees"}:
        assert not tr.writes
        return
    assert [w["kind"] for w in tr.writes] == (["ENTRY"] if execution else ["ENTRY", "OCO"])
    await worker.cycle(ident, sessions=sessions, transport=tr, clock=lambda: now)
    async with sessions() as db:
        assert (await db.get(Position, ident)).observation["protected"] == 2
    now = datetime.fromisoformat(plan["expires"]) - timedelta(minutes=15)
    for _ in range(4):
        await worker.cycle(ident, sessions=sessions, transport=tr, clock=lambda: now)
    assert [w["kind"] for w in tr.writes] == (["ENTRY"] if execution else ["ENTRY", "OCO"]) + [
        "CANCEL_GROUP",
        "CLOSE",
    ]
    async with sessions() as db:
        p = await db.get(Position, ident)
        assert p.state == "CLOSED" and D(p.observation["realizedGrossUsd"]) == 4
        if fault == "execute_bracket":
            assert D(p.observation["realizedNetUsd"]) == D("3.85")
            assert p.observation["feeEvidenceRef"] == "fixture-statement"
        else:
            assert p.observation["realizedNetUsd"] is None
    if execution:
        buy = wires[0][2]
        assert buy["order_class"] == "bracket" and buy["time_in_force"] == "gtc"
        assert buy["type"] == "limit" and buy["limit_price"] == plan["limit"]
        assert buy["take_profit"] == {"limit_price": plan["target"]}
        assert buy["stop_loss"] == {"stop_price": plan["stop"]}
        assert wires[1][:2] == ("DELETE", "/v2/orders/" + tr.writes[1]["key"])
        assert wires[2][2]["side"] == "sell" and wires[2][2]["qty"] == buy["qty"] == "2"
    if fault == "execute_bracket_no_fees":
        ref = auth.digest(p.observation["executions"])
        monkeypatch.setitem(
            momentum_pnl.FINAL_FEES,
            (scope, "a", native, ident, ref),
            momentum_pnl.FinalFees("fixture-late-statement", D(".20")),
        )
        await worker.cycle(ident, sessions=sessions, transport=tr, clock=lambda: now)
        async with sessions() as db:
            assert D((await db.get(Position, ident)).observation["realizedNetUsd"]) == D("3.80")
        assert len(wires) == 3
