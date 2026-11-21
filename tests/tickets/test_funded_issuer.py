import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import settings
from app.services.funded_issuer import Quote, issue


@pytest.fixture
async def book(db, monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "INSTALLATION_ID", "race")
    scope = "test:race"
    for stmt in [
        "INSERT INTO trading_gates(environment,installation_id,gate_status) VALUES ('test','race','OPEN')",
        """INSERT INTO mandates(id,scope,revision,targets,drift_threshold_pct,confirmed_at,confirmed_by)
           VALUES ('mandate',:s,1,'{}',5,now(),'owner')""",
        "INSERT INTO strategies(id,name,version,status) VALUES('strategy','offline','v1','PAPER_ELIGIBLE')",
        """INSERT INTO scan_runs(id,strategy_id,scope,status,started_at,completed_at)
           VALUES ('scan','strategy',:s,'COMPLETED',now(),now())""",
    ]:
        await db.execute(text(stmt), {"s": scope})
    for acct in ["a", "b"]:
        for stmt in [
            """INSERT INTO accounts(id,scope,type,name,sync_status,broker_account_ref)
               VALUES (:a,:s,'TAXABLE','fixture','SYNCED',:a)""",
            """INSERT INTO book_snapshots(id,scope,account_id,source_id,file_digest,snapshot_type,
               as_of_utc,received_utc,effective_utc,matched) VALUES (:a,:s,:a,'offline','fixture','FULL',now(),now(),now(),true)""",
            """INSERT INTO risk_snapshots(id,scope,as_of_utc,equity_usd,household_equity_usd,risk_fraction,
            funded_account_id,funding_evidence_ref,settled_cash_usd,remaining_heat_usd,sector_caps,existing_sector_usd,pending_reserves)
            VALUES (:a,:s,now(),72000,100000,0.005,:a,'fixture-funding',50000,1000,'{"TECH":"0.25"}',
            '{"TECH":"22000"}','{"TECH":"1339.40"}')""",
            """INSERT INTO signals(id,scan_run_id,instrument_id,display_ticker,sue,entry_reference_price,stop_price,
               proposed_bound,session_window,eligibility_status) VALUES (:a,'scan',:a,'EX',1,82,75.80,83.03,'test','ELIGIBLE')""",
        ]:
            await db.execute(text(stmt), {"s": scope, "a": acct})
    await db.commit()
    now = datetime.now(UTC)

    def args(signal, account):
        return dict(
            signal_id=signal,
            account_id=account,
            risk_id=account,
            sector="TECH",
            fee=D("1.99"),
            observed_at=now - timedelta(seconds=5),
            expires_at=now + timedelta(seconds=40),
            policy_id="offline-reference",
            quote=Quote(
                signal,
                now,
                now - timedelta(minutes=2),
                now + timedelta(hours=1),
                D(82),
                D("81.99"),
                D(82),
                "offline-quote",
            ),
        )

    return SimpleNamespace(scope=scope, id="owner"), args


async def test_reconciled_household_inputs_size_funded_ticket(book, engine):
    from app.models.book_snapshot import BookSnapshot
    from app.models.mandate import Mandate
    from app.services.funding_evidence import Movement
    from app.services.household_funding import Book, CashProof, Line, stage_test_snapshot

    user, args = book
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions.begin() as db:
        now = datetime.now(UTC)
        m = await db.get(Mandate, "mandate")
        m.desk_terms = {"accountIds": ["a", "b"], "cashReserveUsd": "100"}
        books = []
        for account, held, buy in [("a", 200, 40), ("b", 300, 60)]:
            snap = await db.get(BookSnapshot, account)
            snap.as_of_utc = now
            snap.control_total = D(10000)
            books.append(
                Book(
                    account,
                    snap.id,
                    snap.source_id,
                    now,
                    D(10000),
                    D(10000 - held),
                    (Line("position", "TECH", D(held), D(10)),),
                    (Line("order", "TECH", D(buy), D(4), D(1)),),
                    True,
                )
            )
        await db.flush()
        inputs = dict(
            account_id="a",
            mandate_id=m.id,
            cash_proof=CashProof(
                "a",
                D(9700),
                now - timedelta(days=1),
                "verified-open",
                "complete-movements",
                (Movement("a", "sale", now, None, D(100)),),
                True,
                True,
            ),
            policy_ref="offline-only",
            risk_fraction=D(".005"),
            sector_caps={"TECH": D(".035")},
            heat_cap=D(".05"),
        )
        with pytest.raises(ValueError, match="HOUSEHOLD_COVERAGE_MISMATCH"):
            await stage_test_snapshot(db, user, books=books[:1], **inputs)
        risk = await stage_test_snapshot(db, user, books=books, **inputs)
        assert (risk.settled_cash_usd, risk.gross_exposure_usd, risk.household_equity_usd) == (
            D("9559"),
            D("240"),
            D("20000"),
        )
        ticket = await issue(db, user, **(args("a", "a") | dict(risk_id=risk.id)))
        assert ticket.risk_snapshot_id == risk.id and ticket.proposed_shares == 1


async def synthetic_release(db, monkeypatch, version, fault=None):
    """Offline only. Register real windows; pin only this test process's synthetic review."""
    from dataclasses import replace
    from sqlalchemy import select
    from app.models.backtest import ResearchTrial, RegisteredWindow
    from app.research.register_study import Study, register
    from app.research.decisions import digest
    from app.research.sec_portfolio import POLICY
    from app.research.sec_basic_entry import POLICY as BASIC
    from app.research.sec_yoy import BASIC_VERSION, VERSION
    from app.services import sec_qualification as q

    from app.services.day_execution import STUDY_POLICY

    param = digest(
        STUDY_POLICY
        if version == STUDY_POLICY["selection"]
        else BASIC
        if version == BASIC_VERSION
        else POLICY
    )
    windows = [
        dict(phase=phase, start=f"200{i}-01-01", end=f"200{i}-12-31", datasetDigest=digest(phase))
        for i, phase in enumerate(("DEVELOPMENT", "WALK_FORWARD", "LOCKED_HOLDOUT"))
    ]
    study = dict(
        studyId="synthetic",
        strategyVersion=version,
        parameterDigest=param,
        sourceEvidenceRef="fixture:generated",
        windows=windows,
    )
    await register(db, Study.model_validate(study))
    window = await db.scalar(
        select(RegisteredWindow).where(RegisteredWindow.phase == "LOCKED_HOLDOUT")
    )
    gates = [
        dict(name=name, population=pop, value=val, status="PASS")
        for name, pop, val in (
            ("closed_trades", "DEVELOPMENT", 100),
            ("closed_trades", "HOLDOUT", 30),
            ("net_expectancy", "HOLDOUT", "0.16"),
            ("win_rate", "HOLDOUT", "0.36"),
            ("profit_factor", "HOLDOUT", "1.31"),
            ("max_drawdown", "HOLDOUT", "0.19"),
            ("sharpe", "HOLDOUT", "0.51"),
            ("walk_forward_efficiency", "VALIDATION", "0.51"),
        )
    ]
    report = dict(
        reportId="synthetic-review",
        assignedStatus="PAPER_ELIGIBLE",
        lockedHoldout=True,
        strategyVersion=version,
        parameterDigest=param,
        datasetDigest=window.dataset,
        trialRegistryId=window.registry_id,
        benchmark="SPY_TOTAL_RETURN",
        study=study,
        evidenceRefs=["fixture:independent"],
        gates=gates,
        windowComparisons=[
            dict(w, netPortfolioReturn="0.01", spyTotalReturn="0.02") for w in windows
        ],
    )
    if fault == "comparison":
        del report["windowComparisons"][-1]["spyTotalReturn"]
    if fault in {"threshold", "invalid"}:
        gates[-1]["value"] = "0.50" if fault == "threshold" else "NaN"
    db.add(
        ResearchTrial(
            id=report["reportId"],
            mode="PAPER",
            scope="other" if fault == "scope" else window.scope,
            registry_id=window.registry_id,
            state="COMPLETE",
            report=report,
            terms=dict(window=window.phase, registration=window.terms),
        )
    )
    await db.flush()
    release = q.ReviewedRelease(
        report["reportId"],
        digest(report),
        digest(study),
        param,
        "fixture:independent",
        datetime.now(UTC) + timedelta(seconds=-1 if fault == "expired" else 35),
    )
    if fault == "digest":
        release = replace(release, report_digest="0" * 64)
    if fault == "study":
        release = replace(release, study_digest="0" * 64)
    key = (
        (VERSION if version == BASIC_VERSION else BASIC_VERSION) if fault == "version" else version
    )
    monkeypatch.setitem(q.RELEASES, key, release)
    return release


@pytest.mark.parametrize(
    "block",
    [
        None,
        "cap",
        "no_release",
        "wrong_grant",
        "stale_quote",
        "paused",
        "auto",
        "auto_late_approval",
        "auto_late_send",
        "auto_late_source",
        "auto_native",
        "auto_native_balance_dropped",
        "auto_native_open_order",
        "auto_native_session",
        "auto_native_session_revoked",
        "auto_native_session_no_release",
    ],
)
async def test_rules_day_concurrent_review_one_ticket_no_intent(
    book, engine, monkeypatch, block, tmp_path
):
    from hashlib import sha256
    from app.models.day_review import DayPreflight
    from app.models.strategy import StrategyActivation
    from app.services import (
        activations,
        strategy_agent as agent,
        strategy_review,
        order_review_queue,
    )
    from app.services.day_universe import DayUniverse
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    user, args = book
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    slot = now.replace(second=0, microsecond=0)
    close = now + timedelta(hours=1)
    version = agent.day_breakout.VERSION
    monkeypatch.setattr(
        agent.day_breakout, "windows", lambda *_: [(now - timedelta(hours=1), close)]
    )
    asset = "8032eff1-22e1-4ef0-820e-c09cabef073b"
    snap = "f" * 64
    bar = (slot - timedelta(minutes=1)).isoformat()
    sid = sha256(f"{version}:{snap}:EX:{bar}".encode()).hexdigest()
    key = Ed25519PrivateKey.generate()
    monkeypatch.setattr(
        settings, "STRATEGY_GRANT_PUBLIC_KEY", key.public_key().public_bytes_raw().hex()
    )
    monkeypatch.setattr(settings, "OWNER_SUBJECT", user.id)
    async with sessions.begin() as db:
        rel = await synthetic_release(db, monkeypatch, version)
        a = StrategyActivation(
            id="act",
            scope=user.scope,
            actor=user.id,
            account_id="a",
            version=version,
            mode="PAPER",
            active=True,
            revision=1,
            next_check=now,
            requested_limits=dict(
                maxOrderUsd="300",
                maxTotalUsd="300",
                maxOrders=1,
                maxExposureUsd="300",
                entryApproval="DAY_SESSION_AUTO_V1"
                if (block or "").startswith("auto_native_session")
                else "OWNER_REVIEW",
                **(
                    {
                        "sessionDate": slot.astimezone(ZoneInfo("America/New_York"))
                        .date()
                        .isoformat()
                    }
                    if (block or "").startswith("auto_native_session")
                    else {}
                ),
                protectionPolicy="POST_FILL_GTC_V1",
                **(
                    {"fundingBasis": "DAY_ALPACA_BALANCES_V1"}
                    if block and block.startswith("auto_native")
                    else {}
                ),
                expiresAt=close.isoformat(),
            ),
        )
        db.add(a)
        db.add(
            DayUniverse(
                id=snap,
                scope=user.scope,
                version=version,
                day=slot.astimezone(ZoneInfo("America/New_York")).date(),
                captured=now,
                observed=now,
                source_count=1,
                members=[dict(symbol="EX", assetId=asset)],
            )
        )
        await db.flush()
        await activations.approve(
            db,
            user,
            "a",
            activations.GrantApproval(
                revision=1, signatureHex=key.sign(activations.manifest(a).encode()).hex()
            ),
        )
        item = dict(
            state="CONFIRMED",
            symbol="EX",
            instrumentId=asset,
            signalId=sid,
            expiresAt=(
                now + timedelta(seconds=2 if block and block.startswith("auto_late") else 9)
            ).isoformat(),
            evidence=dict(
                barStart=bar,
                quoteAt=now.isoformat(),
                ask="83.03",
                bid="82.99",
                rangeHigh="82.80",
                rangeLow="75.80",
            ),
        )
        baseline = dict(
            strategyVersion=version,
            observationKind="ON_DEMAND",
            feed="iex",
            asOf=now.isoformat(),
            baselineDecisionAt=now.isoformat(),
            items=[item],
            universeSnapshot=dict(id=snap, assetIds={"EX": asset}),
        )
        rid = await agent.publish(db, a.id, a.revision, slot, baseline, {}, now)
        from app.models.strategy_agent import AgentRun

        h = (await db.get(AgentRun, rid)).baseline["rulesHandoffs"][sid]["terms"]
        await db.execute(text("update strategies set version=:v"), {"v": version})
        automatic = block is not None and block.startswith("auto")
        if block is None or automatic:
            evidence = await _account_source_fixture(
                db,
                user,
                monkeypatch,
                now,
                close,
                asset,
                rid,
                sid,
                h,
                automatic,
                bool(block and block.startswith("auto_native")),
            )
            if block and block.startswith("auto_native"):
                from app.models.mandate import Mandate
                from app.models.risk import RiskSnapshot
                from app.services.day_account_source import ENROLLED

                assert (user.scope, "a") not in ENROLLED
                m = await db.get(Mandate, "mandate")
                m.desk_terms = m.desk_terms | dict(
                    dayInstrumentTerms={
                        asset: dict(
                            sector="TECH",
                            sectorRef="offline:sector",
                            feeUsd="1.99",
                            feeRef="offline:fees",
                        )
                    }
                )
                risk = await db.get(RiskSnapshot, "a")
                risk.as_of_utc = now
                risk.gross_exposure_usd = D(0)
                risk.settled_cash_usd = None
                risk.funding_evidence_ref = None
                evidence[3]["account"].update(currency="USD", buying_power="280")
        else:
            await _stage_legacy_fixture(db, user, now, rid, sid, asset, a, h, rel, block)

        if block == "paused":
            a.active = False
        if block == "no_release":
            from app.services.sec_qualification import RELEASES

            monkeypatch.delitem(RELEASES, version)

    if automatic:
        await _deadline_handoff(sessions, user, sid, h, evidence, key, monkeypatch, block, tmp_path)
    else:
        await _review_assertions(sessions, user, sid, block)


async def _account_source_fixture(
    db, user, monkeypatch, now, close, asset, rid, sid, h, automatic=False, native=False
):
    from app.models.account import Account
    from app.models.book_snapshot import BookSnapshot
    from app.models.mandate import Mandate
    from app.services import day_account_source as src
    from app.research.decisions import digest
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.exceptions import InvalidSignature
    import rfc8785

    a = await db.get(Account, "a")
    a.method = "BROKER_READ"
    a.provider = "ALPACA"
    b = await db.get(BookSnapshot, "a")
    b.as_of_utc = now
    b.control_total = D(72000)
    m = await db.get(Mandate, "mandate")
    m.desk_terms = dict(accountIds=["a"], cashReserveUsd="100")
    await db.flush()
    policy = dict(
        mandateId="mandate", riskFraction="0.005", heatCap="0.05", sectorCaps={"TECH": "0.25"}
    )
    key = Ed25519PrivateKey.generate()
    body = dict(
        profile="DAY_ACCOUNT_LEDGER_V1",
        scope=user.scope,
        deskAccount="a",
        nativeAccount="a",
        assetId=asset,
        runId=rid,
        signalId=sid,
        termsDigest=h["termsDigest"],
        currency="USD",
        asOf=now.isoformat(),
        expiresAt=close.isoformat(),
        positions=[],
        riskPolicy=policy,
        openingRef="offline:statement",
        coverageRef="offline:complete",
        sectorRef="offline:classification",
        sector="TECH",
        feeRef="offline:fees",
        bookRef=b.source_id,
        snapshotId=b.id,
        cashUsd="72000",
        equityUsd="72000",
        maxFeeUsd="1.99",
        openingUsd="72000",
        openingAt=(now - timedelta(days=1)).isoformat(),
        movements=[],
        coverageComplete=True,
        openingFullySettled=True,
    )
    packet = dict(body=body, signature=key.sign(rfc8785.dumps(body)).hex())
    obs = dict(
        account=dict(
            status="ACTIVE",
            cash="72000",
            equity="72000",
            trading_blocked=False,
            account_blocked=False,
            trade_suspended_by_user=False,
        ),
        positions=[],
        orders=[],
        native="a",
        start=now,
        end=now,
    )
    if native:
        return None, None, None, obs
    with pytest.raises(ValueError, match="NOT_ENROLLED"):
        await src.stage(db, user, "a", rid, sid, packet, obs)
    en = src.Enrollment(
        user.scope,
        "a",
        "a",
        key.public_key().public_bytes_raw().hex(),
        "offline:review",
        close,
        digest(policy),
    )
    monkeypatch.setitem(src.ENROLLED, (user.scope, "a"), en)
    if automatic:
        return en, key, body, obs
    with pytest.raises(InvalidSignature):
        await src.stage(
            db, user, "a", rid, sid, packet | dict(body=body | dict(maxFeeUsd="0.01")), obs
        )
    with pytest.raises(ValueError, match="POSITIONS_MISMATCH"):
        await src.stage(
            db,
            user,
            "a",
            rid,
            sid,
            packet,
            obs | dict(positions=[dict(asset_id="other", market_value="100")]),
        )
    for change, reason in [
        (dict(openingFullySettled=False), "INCOMPLETE_CASH_LEDGER"),
        (dict(openingUsd="71999"), "BROKER_CASH_TIEOUT_FAILED"),
        (dict(expiresAt=now.isoformat()), "ACCOUNTING_SOURCE_STALE"),
        (dict(assetId="other"), "ACCOUNTING_BINDING_MISMATCH"),
    ]:
        modified = body | change
        with pytest.raises(ValueError, match=reason):
            await src.stage(
                db,
                user,
                "a",
                rid,
                sid,
                dict(body=modified, signature=key.sign(rfc8785.dumps(modified)).hex()),
                obs,
            )
    result = await src.stage(db, user, "a", rid, sid, packet, obs)
    assert result.terms["accountEvidenceDigest"] == digest(body)
    assert await db.scalar(text("select sue is null from signals where id=:sid"), dict(sid=sid))


async def _stage_legacy_fixture(db, user, now, rid, sid, asset, a, h, rel, block):
    from app.models.day_review import DayPreflight

    await db.execute(
        text(
            "insert into scan_runs(id,strategy_id,scope,status,started_at,completed_at) values(:r,'strategy',:s,'COMPLETED',:t,:t)"
        ),
        dict(r=rid, s=user.scope, t=now),
    )
    await db.execute(
        text("update signals set id=:sid,scan_run_id=:r,instrument_id=:asset where id='a'"),
        dict(sid=sid, r=rid, asset=asset),
    )
    await db.execute(text("update risk_snapshots set gross_exposure_usd=0"))
    db.add(
        DayPreflight(
            run_id=rid,
            sid=sid,
            risk_id="a",
            terms=dict(
                scope=user.scope,
                accountId="a",
                revision=1,
                assetId=asset,
                grantDigest=a.signed_grant["digest"] if block != "wrong_grant" else "other",
                termsDigest=h["termsDigest"],
                qualificationDigest=rel.report_digest,
                observedAt=(now - timedelta(seconds=3)).isoformat(),
                quoteAt=(
                    now - timedelta(seconds=20) if block == "stale_quote" else now
                ).isoformat(),
                feed="iex",
                fundingRef="fixture-funding",
                positionRef="fixture",
                feeRef="fixture",
                sectorRef="fixture",
                quoteRef="fixture",
                feeUsd="1.99",
                equityUsd="72000",
                positions=[]
                if block != "cap"
                else [dict(asset_id="other", market_value="10800.01")],
                openTargetOrders=[],
                sector="TECH",
                ask="83.03",
                bid="82.99",
            ),
        )
    )


async def _deadline_handoff(sessions, user, sid, h, evidence, owner, monkeypatch, case, tmp_path):
    from sqlalchemy import select
    import json, tempfile, os
    from dataclasses import replace
    from pathlib import Path
    from uuid import uuid4
    import httpx, uvicorn
    from scripts.day_account_producer import app_for
    from app import day_funding_worker as delivery
    from app.services import (
        day_account_source as source,
        day_gateway,
        postfill_engine,
        ticket_service as ts,
        order_review_queue,
    )
    from app.models.day_review import FundingDelivery
    from app.models.ticket import EnrolledSigner, TicketLeg
    from app.schemas.tickets import AuthorizeIn
    from app.brokers import postfill, alpaca_paper as paper

    deadline = datetime.fromisoformat(h["entryExpiresAt"])

    async def expire():
        await asyncio.sleep(max(0, (deadline - datetime.now(UTC)).total_seconds()) + 0.01)

    en, key, body, obs = evidence
    if case.startswith("auto_native_session"):
        return await _session_trade(sessions, user, sid, h, obs, monkeypatch, case, tmp_path)
    if case.startswith("auto_native"):

        async def sample(account):
            assert account == "a"
            return obs

        async def forbidden(*args):
            pytest.fail("Alpaca-balance funding contacted external accounting")

        await asyncio.gather(
            *(delivery.one(sessions=sessions, observe=sample, request=forbidden) for _ in range(2))
        )
    else:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / (h["instrumentId"] + ".json")
            with os.fdopen(os.open(path, os.O_EXCL | os.O_CREAT | os.O_WRONLY, 0o600), "w") as f:
                json.dump(
                    {
                        k: v
                        for k, v in body.items()
                        if k not in {"runId", "signalId", "termsDigest"}
                    },
                    f,
                )
            sock = str(Path(tmp) / "s")
            monkeypatch.setitem(source.ENROLLED, (user.scope, "a"), replace(en, socket_path=sock))
            server = uvicorn.Server(
                uvicorn.Config(
                    app_for(Path(tmp), key, user.scope, "a", "a"),
                    uds=sock,
                    access_log=False,
                    log_level="error",
                )
            )
            task = asyncio.create_task(server.serve())

            async def sample(account):
                assert account == "a"
                if case == "auto_late_source":
                    await expire()
                return obs

            try:
                async with asyncio.timeout(1):
                    while not server.started:
                        await asyncio.sleep(0.005)
                # Independent workers compete for the durable publication claim.
                await asyncio.gather(
                    *(delivery.one(sessions=sessions, observe=sample) for _ in range(2))
                )
            finally:
                server.should_exit = True
                await task
    async with sessions.begin() as db:
        job = await db.get(FundingDelivery, (h["runId"], sid))
        if case == "auto_late_source":
            assert job.state == "EXPIRED" and job.ticket_id is None
            for table in ("day_review_preflights", "tickets", "reservations", "order_wal_events"):
                assert await db.scalar(text("select count(*) from " + table)) == 0
            return
        assert job.state == "READY" and job.started <= job.finished < deadline, job.reason
        ticket = (await order_review_queue.read_queue(db, user, "a", None, None))["items"][0][
            "ticket"
        ]
        assert ticket["ticketId"] == job.ticket_id
        if case.startswith("auto_native"):
            funding = json.loads(ticket["canonicalManifest"])["paperFunding"]
            assert (
                ticket["units"] == "2"
                and funding["settlement"] == "UNKNOWN"
                and D(funding["capacityUsd"]) == 180
            )
            assert await db.scalar(
                text("select settled_cash_usd is null from risk_snapshots where id='a'")
            )
        assert await db.scalar(text("select count(*) from order_wal_events")) == 0
        db.add(
            EnrolledSigner(
                key_id="exact",
                actor=user.id,
                scope=user.scope,
                public_key_hex=owner.public_key().public_bytes_raw().hex(),
                expires_at=deadline + timedelta(days=1),
            )
        )

    # Only translate the isolated TEST environment predicate. Verify both
    # signatures, frozen handoff and unrevoked release with production code.
    import rfc8785
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from app.models.ticket import Ticket
    from app.models.strategy import StrategyActivation

    reviewkey = Ed25519PrivateKey.generate()
    async with sessions() as db:
        t = await db.get(Ticket, ticket["ticketId"])
        leg = await db.scalar(select(TicketLeg).where(TicketLeg.ticket_id == t.id))
        a = await db.get(StrategyActivation, "act")
        terms = postfill_engine.frozen_entry(t, leg, user.id, a.signed_grant["digest"])
        end = dict(
            profile="ALPACA_PAPER_DAY_EXIT_V1",
            scope=user.scope,
            strategyVersion=t.strategy_version,
            ticket=t.id,
            leg=leg.id,
            owner=user.id,
            account=terms["account"],
            asset=h["instrumentId"],
            units=terms["qty"],
            termsDigest=h["termsDigest"],
            grant=terms["grantDigest"],
            manifest=t.manifest_digest,
            study=t.qualification_digest,
            sessionClose=h["sessionClose"],
            procedure="CANCEL_OWN_PARENT_CANCEL_OWN_STOPS_MARKET_DAY_REMAINDER",
            evidenceRef="offline:broker-release",
            startsAt=datetime.now(UTC).isoformat(),
            expiresAt=h["sessionClose"],
        )
    release = tmp_path / "offline-e04.json"
    release.write_text(
        json.dumps(
            dict(
                terms=end,
                **{
                    role: k.sign(rfc8785.dumps([role, end])).hex()
                    for role, k in [("owner", owner), ("reviewer", reviewkey)]
                },
            )
        )
    )
    monkeypatch.setattr(settings, "PAPER_DAY_RELEASE_FILE", str(release))
    monkeypatch.setattr(
        settings, "PAPER_DAY_REVIEW_PUBLIC_KEY", reviewkey.public_key().public_bytes_raw().hex()
    )
    monkeypatch.setattr(day_gateway, "qualified_day_endorsement", day_gateway._checked_endorsement)
    command = AuthorizeIn(
        expectedRevision=1,
        grantKind="PAPER_SIGNATURE",
        manifestDigest=ticket["manifestDigest"],
        enrolledKeyId="exact",
        signatureHex=owner.sign(ticket["canonicalManifest"].encode()).hex(),
    )

    async def approve():
        async with sessions.begin() as db:
            await ts.claim(db, ticket["ticketId"], user.scope, user.id, "approve-exact", command)

    if case == "auto_late_approval":
        await expire()
        with pytest.raises(HTTPException):
            await approve()
        from app.services.opening_jobs import expire_unclaimed_review

        async with sessions.begin() as db:
            assert await expire_unclaimed_review(db, datetime.now(UTC))
            assert await db.scalar(text("select status from reservations")) == "RELEASED"
            assert await db.scalar(text("select count(*) from order_wal_events")) == 0
        return
    await approve()
    approved = datetime.now(UTC)
    assert approved < deadline
    if case == "auto_late_send":
        await expire()
    monkeypatch.setattr(postfill, "enabled", lambda: None)
    monkeypatch.setattr(paper, "check_identity", lambda a, b: a["id"] == b or pytest.fail())

    async def read(path, *args, **kwargs):
        if path == "/account":
            return (
                obs["account"]
                | dict(id="a", currency="USD")
                | ({"buying_power": "101"} if case == "auto_native_balance_dropped" else {})
            )
        if path == "/clock":
            return dict(
                is_open=True, timestamp=datetime.now(UTC).isoformat(), next_close=h["sessionClose"]
            )
        if path in {"/orders", "/positions"}:
            return (
                [{"asset_id": "other"}]
                if case == "auto_native_open_order" and path == "/orders"
                else []
            )
        if path.startswith("/assets/"):
            return dict(id=h["instrumentId"], symbol="EX", tradable=True, status="active") | {
                "class": "us_equity"
            }
        assert path == "/stocks/EX/quotes/latest"
        return dict(
            symbol="EX",
            quote=dict(
                c=["R"],
                bs=1,
                **{"as": 1},
                bx="V",
                ax="V",
                bp="82.99",
                ap="83.03",
                t=datetime.now(UTC).isoformat(),
            ),
        )

    monkeypatch.setattr(paper, "read", read)
    writes = []

    async def respond(req):
        writes.append(datetime.now(UTC))
        wire = json.loads(req.content)
        assert req.method == "POST" and wire["client_order_id"] == leg and wire["side"] == "buy"
        return httpx.Response(
            200,
            json=wire
            | dict(
                id=str(uuid4()),
                asset_id=h["instrumentId"],
                filled_qty="0",
                status="new",
                updated_at=writes[-1].isoformat(),
            ),
        )

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(respond), **kw)
    )
    async with sessions() as db:
        leg = await db.scalar(select(TicketLeg.id).where(TicketLeg.ticket_id == ticket["ticketId"]))
    from app.postfill_worker import cycle

    send = postfill.send

    async def checked_send(*args, **kwargs):
        try:
            return await send(*args, **kwargs)
        except Exception as exc:
            if case in {"auto_native_balance_dropped", "auto_native_open_order"}:
                raise
            pytest.fail(f"test transport refused: {exc}")

    monkeypatch.setattr(postfill, "send", checked_send)

    if case == "auto":
        await asyncio.sleep(settings.POSTFILL_POLL_SECONDS)
    await cycle(sessions=sessions)
    await postfill_engine.start_entry(leg, sessions=sessions)
    if case in {"auto_late_send", "auto_native_balance_dropped", "auto_native_open_order"}:
        assert writes == []
    else:
        ack = datetime.now(UTC)
        assert len(writes) == 1 and approved <= writes[0] <= ack < deadline
        print(
            "synthetic DAY timing ms:",
            dict(
                source_to_ticket=round((job.finished - job.started).total_seconds() * 1000),
                approval_to_post=round((writes[0] - approved).total_seconds() * 1000),
                remaining_at_ack=round((deadline - ack).total_seconds() * 1000),
            ),
        )


async def _session_trade(sessions, user, sid, h, obs, monkeypatch, case, tmp_path):
    import json
    from uuid import uuid4
    import httpx, rfc8785
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from app import day_funding_worker as delivery
    from app.brokers import alpaca_paper as paper, postfill
    from app.models.day_review import FundingDelivery
    from app.models.strategy import StrategyActivation
    from app.services import day_gateway, postfill_engine as worker, sec_qualification
    from app.services.trade_receipts import receipt

    async with sessions() as db:
        a = await db.get(StrategyActivation, "act")
        body = dict(
            profile="DAY_SESSION_BROKER_RELEASE_V1",
            scope=user.scope,
            strategyVersion=a.version,
            owner=user.id,
            account="a",
            asset=h["instrumentId"],
            grant=a.signed_grant["digest"],
            study=sec_qualification.RELEASES[a.version].report_digest,
            sessionClose=h["sessionClose"],
            procedure="CANCEL_OWN_PARENT_CANCEL_OWN_STOPS_MARKET_DAY_REMAINDER",
            sessionDate=a.requested_limits["sessionDate"],
            protectionPolicy="POST_FILL_GTC_V1",
            entryPolicy=h["profile"],
            evidenceRef="offline:review",
        )
    reviewer = Ed25519PrivateKey.generate()
    path = tmp_path / "session-release.json"
    if case != "auto_native_session_no_release":
        path.write_text(
            json.dumps(
                dict(
                    terms=body,
                    reviewer=reviewer.sign(rfc8785.dumps(["session-reviewer", body])).hex(),
                )
            )
        )
    monkeypatch.setattr(settings, "PAPER_DAY_RELEASE_FILE", str(path))
    monkeypatch.setattr(
        settings, "PAPER_DAY_REVIEW_PUBLIC_KEY", reviewer.public_key().public_bytes_raw().hex()
    )
    monkeypatch.setattr(day_gateway, "qualified_day_endorsement", day_gateway._checked_endorsement)

    async def sample(_):
        return obs

    await asyncio.gather(*(delivery.one(sessions=sessions, observe=sample) for _ in range(2)))
    async with sessions() as db:
        j = await db.get(FundingDelivery, (h["runId"], sid))
        if case == "auto_native_session_no_release":
            assert j.state == "BLOCKED" and j.reason == "DAY_GATEWAY_ENDORSEMENT_REQUIRED"
            for table in ("tickets", "reservations", "order_wal_events", "strategy_grant_charges"):
                assert await db.scalar(text("select count(*) from " + table)) == 0
            return
        assert j.state == "AUTHORIZED", j.reason
        leg = await db.scalar(text("select leg_id from managed_entries"))
        assert await db.scalar(text("select count(*) from ticket_signers")) == 0
    rows = {}
    fills = []
    writes = []
    monkeypatch.setattr(postfill, "enabled", lambda: None)

    async def send(terms, *, prewrite=None):
        if prewrite:
            await prewrite()
        wire = postfill.payload(terms)
        key = terms["clientId"]
        assert key not in rows
        writes.append(wire["side"] + ":" + wire["type"])
        rows[key] = wire | dict(
            id=str(uuid4()),
            asset_id=h["instrumentId"],
            status="new",
            filled_qty="0",
            updated_at=datetime.now(UTC).isoformat(),
        )
        raise httpx.ReadTimeout("ack lost")

    async def lookup(terms):
        return rows[terms["clientId"]].copy()

    def fill(row):
        row.update(status="filled", filled_qty=row["qty"], updated_at=datetime.now(UTC).isoformat())
        fills.append(
            dict(
                id=str(uuid4()),
                order_id=row["id"],
                activity_type="FILL",
                symbol="EX",
                side=row["side"],
                qty=row["qty"],
                price="83",
                transaction_time=row["updated_at"],
            )
        )

    async def read(path, *args, **kwargs):
        if path == "/positions":
            n = sum(D(f["qty"]) * (1 if f["side"] == "buy" else -1) for f in fills)
            return [dict(asset_id=h["instrumentId"], side="long", qty=str(n))] if n else []
        if path == "/orders":
            return [r.copy() for r in rows.values() if r["status"] == "new"]
        if path == "/clock":
            return dict(
                is_open=True, next_close=h["sessionClose"], timestamp=datetime.now(UTC).isoformat()
            )
        assert path == "/account/activities/FILL"
        return list(fills)

    async def identity(account):
        assert account == "a"

    async def respond(req):
        if req.method == "DELETE":
            r = next(r for r in rows.values() if r["id"] == req.url.path.split("/")[-1])
            assert r["type"] == "stop"
            writes.append("cancel:stop")
            r["status"] = "canceled"
        else:
            wire = json.loads(req.content)
            assert (wire["type"], wire["side"], wire["time_in_force"], wire["qty"]) == (
                "market",
                "sell",
                "day",
                "2",
            )
            writes.append("sell:market")
            r = rows[wire["client_order_id"]] = wire | dict(
                id=str(uuid4()), asset_id=h["instrumentId"]
            )
            fill(r)
        raise httpx.ReadTimeout("ack lost")

    monkeypatch.setattr(postfill, "send", send)
    monkeypatch.setattr(postfill, "lookup", lookup)
    monkeypatch.setattr(paper, "read", read)
    monkeypatch.setattr(paper, "identity", identity)
    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(respond), **kw)
    )
    await worker.start_entry(leg, sessions=sessions)
    await worker.start_entry(leg, sessions=sessions)
    fill(rows[leg])
    for _ in range(2):
        await worker.reconcile(leg, sessions=sessions)
    assert writes == ["buy:limit", "sell:stop"]
    if case == "auto_native_session_revoked":
        async with sessions.begin() as db:
            (await db.get(StrategyActivation, "act")).active = False

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(h["exitTargetAt"]) + timedelta(seconds=1)

    monkeypatch.setattr(day_gateway, "datetime", Clock)
    for _ in range(4):
        await worker.reconcile(leg, sessions=sessions)
    if case == "auto_native_session_revoked":
        assert writes == ["buy:limit", "sell:stop"]
    else:
        assert writes == ["buy:limit", "sell:stop", "cancel:stop", "sell:market"]
        async with sessions() as db:
            assert (await receipt(db, user, j.ticket_id))["state"] == "CLOSED"


async def _review_assertions(sessions, user, sid, block):
    from app.services import order_review_queue, strategy_review

    async def prepare():
        async with sessions.begin() as db:
            return await strategy_review.prepare(db, user, "a", sid)

    async with sessions.begin() as db:
        assert (await order_review_queue.read_queue(db, user, "a", None, None))["items"][0][
            "ticket"
        ] is None
    if block:
        with pytest.raises(HTTPException) as exc:
            await prepare()
        assert (
            exc.value.detail["error"]
            == {
                "cap": "DAY_ACCOUNT_EVIDENCE_MISMATCH",
                "no_release": "STRATEGY_QUALIFICATION_REQUIRED",
                "wrong_grant": "DAY_PREFLIGHT_BINDING_MISMATCH",
                "stale_quote": "DAY_PREFLIGHT_INVALID",
                "paused": "ACTIVATION_PAUSED",
            }[block]
        )
        async with sessions() as db:
            for table in ("tickets", "reservations", "strategy_grant_charges", "order_wal_events"):
                assert await db.scalar(text(f"select count(*) from {table}")) == 0
        return
    x, y = await asyncio.gather(prepare(), prepare())
    assert x == y and x["signalId"] == sid and x["units"] == "3"
    async with sessions.begin() as db:
        q = (await order_review_queue.read_queue(db, user, "a", None, None))["items"][0]
        assert (
            q["disposition"] == "READY_TO_APPROVE"
            and q["ticket"] == x
            and q["ticketId"] == x["ticketId"]
        )
        for table, count in [
            ("tickets", 1),
            ("reservations", 1),
            ("strategy_grant_charges", 1),
            ("order_wal_events", 0),
        ]:
            assert await db.scalar(text(f"select count(*) from {table}")) == count


@pytest.mark.parametrize("basic", [True, False])
@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "expired",
        "scope",
        "digest",
        "version",
        "study",
        "comparison",
        "threshold",
        "invalid",
    ],
)
async def test_no_sec_ticket_without_matching_review(book, db, monkeypatch, basic, fault):
    from app.research.sec_yoy import BASIC_VERSION, VERSION

    user, args = book
    version = BASIC_VERSION if basic else VERSION
    await db.execute(text("update strategies set version=:v"), {"v": version})
    if fault != "missing":
        await synthetic_release(db, monkeypatch, version, fault)
    with pytest.raises(HTTPException) as denial:
        await issue(db, user, **args("a", "a"))
    assert denial.value.detail["error"] == "STRATEGY_QUALIFICATION_REQUIRED"
    for table in (
        "tickets",
        "reservations",
        "strategy_grant_charges",
        "entry_releases",
        "ticket_claims",
        "managed_entries",
        "order_wal_events",
    ):
        assert await db.scalar(text(f"select count(*) from {table}")) == 0


@pytest.mark.parametrize(
    "ready",
    [
        True,
        False,
        "sip_denied",
        "gateway_cycle",
        "owner_review",
        "expired_before_send",
        "source_worker",
        "basic_worker",
    ],
)
async def test_opening_worker_claims_signed_filing_once_or_explains_missing_proof(
    book, engine, monkeypatch, ready, tmp_path, request
):
    from uuid import uuid4
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from app.models.opening import OpeningJob
    from app.models.strategy import ActivationRun, DeskScan, StrategyActivation
    from app.research.decisions import digest
    from app.research.sec_yoy import VERSION
    from app.services import opening_jobs as jobs, sec_handoff
    from app.services.activations import manifest, approve, GrantApproval

    user, args = book
    monkeypatch.setattr(settings, "OWNER_SUBJECT", user.id)
    signer = Ed25519PrivateKey.generate()
    monkeypatch.setattr(
        settings, "STRATEGY_GRANT_PUBLIC_KEY", signer.public_key().public_bytes_raw().hex()
    )
    now = datetime.now(UTC)
    from app import basic_observer
    from app.research.sec_yoy import BASIC_VERSION

    if ready == "basic_worker":
        VERSION = BASIC_VERSION
    op = now - timedelta(seconds=5, minutes=17 if ready == "basic_worker" else 0)
    close = now + timedelta(hours=6)
    for module in [jobs, sec_handoff, basic_observer]:
        monkeypatch.setattr(module, "entry_window", lambda _: (op, close))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    asset = str(uuid4())
    sid = "filing-signal"
    cik = "CIK:0000000001"
    url = "offline:filing"
    event = digest([user.scope, user.id, "PAPER", "a", VERSION, cik, url])
    async with sessions.begin() as db:
        await db.execute(text("update strategies set version=:v"), {"v": VERSION})
        release = await synthetic_release(db, monkeypatch, VERSION)
        await db.execute(text("update risk_snapshots set gross_exposure_usd=0"))
        a = StrategyActivation(
            id="scheduled",
            scope=user.scope,
            actor=user.id,
            mode="PAPER",
            account_id="a",
            version=VERSION,
            revision=1,
            active=True,
            next_check=close,
            requested_limits=dict(
                maxOrderUsd="300",
                maxTotalUsd="300",
                maxExposureUsd="500",
                maxOrders=1,
                expiresAt=close.isoformat(),
                protectionPolicy="POST_FILL_GTC_V1",
                timedExitPolicy="CURRENT_GRANT_SESSION20_V1",
            ),
        )
        if ready == "owner_review":
            a.requested_limits = a.requested_limits | {"entryApproval": "OWNER_REVIEW"}
        batch = DeskScan(
            id="batch",
            scope=user.scope,
            mode="PAPER",
            session=op.date(),
            created=op,
            result=dict(
                strategyVersion=VERSION, coverage="PARTIAL", evaluated=1, matched=1, reasonCodes=[]
            ),
            selections=[
                dict(
                    signalId=sid,
                    instrumentId=cik,
                    symbol="EX",
                    eligibility="ACTIONABLE",
                    stage="MATCHED",
                    reasonCodes=["SEC_FILED_EPS"],
                )
            ],
            evidence={sid: dict(strategyVersion=VERSION, vetoes=[], citations=[url])},
        )
        db.add_all([a, batch])
        await db.flush()
        await approve(
            db,
            user,
            "a",
            GrantApproval(revision=1, signatureHex=signer.sign(manifest(a).encode()).hex()),
        )
        decision = dict(
            signalId=sid,
            eventKey=event,
            state="QUEUED",
            reasonCodes=[],
            brokerOrderId=None,
            symbol="EX",
        )
        run = ActivationRun(
            id="r",
            activation_id=a.id,
            revision=1,
            version=VERSION,
            session=batch.session,
            observed=op,
            scan_id=batch.id,
            result=dict(orderDecisions=[decision], reasons=[], coverage="PARTIAL"),
        )
        db.add(run)
        await db.flush()
        await jobs.enqueue(db, a, run, decision, now)
        if ready is True or ready in {
            "gateway_cycle",
            "owner_review",
            "expired_before_send",
            "source_worker",
            "basic_worker",
        }:
            sig = sec_handoff.funded_signal_id(batch.id, sid, asset, VERSION)
            await db.execute(
                text("update signals set id=:s,instrument_id=:asset where id='a'"),
                {"s": sig, "asset": asset},
            )
            j = await db.get(OpeningJob, digest(["r", sid]))
            data = args("a", "a")
            if ready in {"source_worker", "basic_worker"}:
                import json, rfc8785
                from app.models.book_snapshot import BookSnapshot
                from app.models.mandate import Mandate
                from app.services import opening_underwriter as uw

                source = Ed25519PrivateKey.generate()
                monkeypatch.setattr(settings, "OPENING_EVIDENCE_DIR", str(tmp_path))
                monkeypatch.setattr(
                    settings,
                    "OPENING_EVIDENCE_PUBLIC_KEY",
                    source.public_key().public_bytes_raw().hex(),
                )
                (await db.get(Mandate, "mandate")).desk_terms = dict(
                    accountIds=["a", "b"], cashReserveUsd="100"
                )
                books = []
                for account, held in [("a", 200), ("b", 300)]:
                    snap = await db.get(BookSnapshot, account)
                    snap.as_of_utc = now
                    snap.control_total = D(10000)
                    books.append(
                        dict(
                            account=account,
                            snapshot=snap.id,
                            source_ref=snap.source_id,
                            at=now.isoformat(),
                            equity="10000",
                            cash=str(10000 - held),
                            holdings=[
                                dict(ref="position", sector="TECH", gross=str(held), heat="10")
                            ],
                            external_buys=[],
                            complete_and_reconciled=True,
                        )
                    )
                terms = dict(
                    profile="SEC_OPENING_ACCOUNTING_V1",
                    scope=user.scope,
                    actor=user.id,
                    job=j.id,
                    event=event,
                    revision=1,
                    grantDigest=a.signed_grant["digest"],
                    strategy=VERSION,
                    account="a",
                    nativeAccount="a",
                    asset=asset,
                    symbol="EX",
                    primary="N",
                    policyRef="offline-risk",
                    mappingRef="dated-fixture",
                    mandate="mandate",
                    sector="TECH",
                    fee="1.99",
                    entryBoundUsd="83.03",
                    stopUsd="75.80",
                    issuedAt=j.due.isoformat(),
                    expiresAt=data["expires_at"].isoformat(),
                    books=books,
                    cash=dict(
                        account="a",
                        opening="9800",
                        at=(op - timedelta(days=1)).isoformat(),
                        baseline_ref="verified-test-record",
                        coverage_ref="all-movements",
                        movements=[],
                        complete=True,
                        opening_fully_settled=True,
                    ),
                    riskFraction="0.005",
                    sectorCaps={"TECH": "0.030"},
                    heatCap="0.05",
                )
                (tmp_path / (j.id + ".json")).write_text(
                    json.dumps(dict(terms=terms, signature=source.sign(rfc8785.dumps(terms)).hex()))
                )

                async def observed_quote(account, aid, symbol, primary, window):
                    assert account.id == "a" and aid == asset and symbol == "EX"
                    return Quote(
                        asset,
                        datetime.now(UTC),
                        *window,
                        D(82),
                        D("81.99"),
                        D(82),
                        "observed-fixture",
                    )

                monkeypatch.setattr(uw, "read_opening", observed_quote)
            else:
                await jobs.publish_preflight(
                    db,
                    j,
                    a,
                    risk_id="a",
                    sector="TECH",
                    fee=D("1.99"),
                    policy_id="offline",
                    observed_at=data["observed_at"],
                    expires_at=data["expires_at"],
                    quote=Quote(
                        asset, now, op, close, D(82), D("81.99"), D(82), "offline-native-quote"
                    ),
                )

    if ready in {"source_worker", "basic_worker"}:
        from datetime import timedelta as delta

        job_key = digest(["r", sid])
        with pytest.raises(ValueError, match="EXPIRED_OR_MISBOUND"):
            uw.load_packet(job_key, data["expires_at"] + delta(seconds=1))
        source_path = tmp_path / (job_key + ".json")
        original = source_path.read_bytes()
        changed = json.loads(original)
        changed["terms"]["fee"] = "0"
        source_path.write_text(json.dumps(changed))
        with pytest.raises(ValueError, match="INVALID_SIGNED"):
            uw.load_packet(job_key, datetime.now(UTC))
        source_path.write_bytes(original)
        if ready == "basic_worker":

            async def sampled(*args):
                return dict(
                    state="PRICE_CHECK_PASSED",
                    assetId=asset,
                    symbol="EX",
                    primary="N",
                    quoteRef="fixture:iex",
                    quoteAt=now.isoformat(),
                    bid="81.99",
                    ask="82",
                    openingPrice="82",
                    limit="83.03",
                    stop="75.80",
                )

            monkeypatch.setattr(basic_observer, "sample", sampled)
            async with sessions() as db:
                assert (await db.get(OpeningJob, job_key)).due == op + timedelta(minutes=17)
            await basic_observer.cycle(sessions)
            await basic_observer.cycle(sessions)

            async def no_realtime_sip(*args):
                pytest.fail("Basic requested a first-minute SIP preflight")

            monkeypatch.setattr(uw, "read_opening", no_realtime_sip)
        await asyncio.gather(uw.cycle(sessions), uw.cycle(sessions))
        async with sessions.begin() as db:
            j = await db.get(OpeningJob, digest(["r", sid]))
            assert j.state == "QUEUED", j.reason
            assert await db.scalar(text("select count(*) from opening_preflights")) == 1
            assert await jobs.consume_one(db, datetime.now(UTC))
            assert not await jobs.consume_one(db, datetime.now(UTC))
            assert await db.scalar(text("select proposed_shares from tickets")) == 1
            assert await db.scalar(text("select count(*) from managed_entries")) == 1
        return
    if ready == "expired_before_send":
        from app import postfill_worker
        from app.brokers import postfill
        from app.services.trade_receipts import receipt

        monkeypatch.setattr(postfill, "enabled", lambda: None)
        async with sessions.begin() as db:
            assert await jobs.consume_one(db, now)

        class Later(datetime):
            @classmethod
            def now(cls, tz=None):
                return close

        monkeypatch.setattr(postfill_worker.engine, "datetime", Later)

        async def unexpected(*_):
            pytest.fail("Expired intent reached broker I/O")

        monkeypatch.setattr(postfill, "send", unexpected)
        monkeypatch.setattr(postfill, "lookup", unexpected)
        for _ in range(2):
            await postfill_worker.cycle(sessions=sessions)
        async with sessions() as db:
            ticket_id = (await db.get(ActivationRun, "r")).result["orderDecisions"][0]["ticketId"]
            obs = await receipt(db, user, ticket_id)
            assert obs["state"] == "EXPIRED" and obs["brokerOrderId"] is None
            assert (
                obs["reservationStatus"] == "RETAINED"
                and "ENTRY_EXPIRED_UNSENT" in obs["reasonCodes"]
            )
        return
    if ready == "gateway_cycle":
        request.getfixturevalue("open_session_calendar")
        import httpx
        from app import postfill_worker
        from app.brokers import alpaca_paper, postfill
        from app.services.trade_receipts import receipt

        # No paper credentials; all broker observations come from this transport.
        sends = []
        native = {}
        activities = []

        async def send(terms, *, prewrite=None):
            if prewrite:
                await prewrite()
            cid = terms["clientId"]
            assert cid not in native
            sends.append(cid)
            native[cid] = postfill.payload(terms) | dict(
                id=str(uuid4()),
                asset_id=asset,
                filled_qty="0",
                status="new",
                updated_at=datetime.now(UTC).isoformat(),
            )
            raise httpx.ReadTimeout("accepted without acknowledgment")

        async def lookup(terms):
            return native[terms["clientId"]].copy()

        async def read(path, *args, **kwargs):
            if path == "/positions":
                qty = sum(int(a["qty"]) * (1 if a["side"] == "buy" else -1) for a in activities)
                return [dict(asset_id=asset, side="long", qty=str(qty))] if qty else []
            if path == "/orders":
                return [r.copy() for r in native.values() if r["status"] == "new"]
            if path == "/clock":
                return dict(
                    is_open=True,
                    timestamp=datetime.now(UTC).isoformat(),
                    next_close=close.isoformat(),
                )
            assert path == "/account/activities/FILL"
            return activities + activities

        monkeypatch.setattr(postfill, "enabled", lambda: None)
        monkeypatch.setattr(postfill, "send", send)
        monkeypatch.setattr(postfill, "lookup", lookup)
        monkeypatch.setattr(alpaca_paper, "read", read)
        async with sessions.begin() as db:
            assert not await jobs.consume_one(db, now, expired_only=True)
            assert await jobs.consume_one(db, now)
            from app.services import sec_qualification as q
            from app.models.protection import ManagedEntry
            from sqlalchemy import select
            from app.services import postfill_engine

            staged = await db.scalar(select(ManagedEntry))
            assert (
                await db.scalar(text("select qualification_digest from tickets"))
                == release.report_digest
            )
            assert await db.scalar(text("select expires_at from tickets")) <= release.expires_at

            def forbidden(*args, **kwargs):
                pytest.fail("Worker re-evaluated research or scan")

            monkeypatch.setattr(q, "require", forbidden)
            monkeypatch.setattr(sec_handoff, "validate", forbidden)
            for field in ("asset", "qty", "price", "stopPrice", "expiresAt", "symbol"):
                with pytest.raises(ValueError, match="frozen ticket"):
                    await postfill_engine._entry_authority(
                        db, staged, dict(staged.terms) | {field: "changed"}
                    )
            async with db.begin_nested() as rollback:
                await db.execute(
                    text("update research_trials set state='CORRECTED' where id=:id"),
                    {"id": release.trial_id},
                )
                with pytest.raises(HTTPException) as denied:
                    await postfill_engine._entry_authority(db, staged, staged.terms)
                assert denied.value.detail["error"] == "DISPATCH_RELEASE_MISSING_OR_REVOKED"
                await rollback.rollback()
        await postfill_worker.cycle(sessions=sessions)
        assert len(sends) == 1
        parent = native[sends[0]]
        stamp = datetime.now(UTC).isoformat()
        parent.update(status="filled", filled_qty="3", updated_at=stamp)
        activities.append(
            dict(
                id="native-exec",
                order_id=parent["id"],
                activity_type="FILL",
                side="buy",
                symbol="EX",
                qty="3",
                price="82",
                transaction_time=stamp,
            )
        )
        await postfill_worker.cycle(sessions=sessions)
        await postfill_worker.cycle(sessions=sessions)
        assert len(sends) == 2 and native[sends[1]]["time_in_force"] == "gtc"
        async with sessions() as db:
            ticket_id = (await db.get(ActivationRun, "r")).result["orderDecisions"][0]["ticketId"]
            obs = await receipt(db, user, ticket_id)
            assert obs["brokerOrderId"] == parent["id"] and obs["protectionStatus"] == "CONFIRMED"
            assert D(obs["verifiedFilledUnits"]) == 3
        # Same signed ticket, isolated session-20 clock and E04 fixture.
        # One share sells during cancellation; the CLS request must be for two.
        from app.services import auction_gateway, timed_exit_review
        import json

        monkeypatch.setattr(timed_exit_review, "review", lambda *_: "SESSION_20_REVIEW_REQUIRED")
        monkeypatch.setattr(timed_exit_review, "session_twenty", lambda *_: close)
        monkeypatch.setattr(
            auction_gateway,
            "qualified_window",
            lambda *_: (op, close - timedelta(minutes=10), "test-window"),
        )

        async def identity(ref):
            assert ref == "a"

        monkeypatch.setattr(alpaca_paper, "identity", identity)
        exits = []

        async def broker_http(req):
            assert req.url.host == "paper-api.alpaca.markets"
            exits.append(req.method)
            if req.method == "DELETE":
                row = native[sends[1]]
                assert req.url.path == "/v2/orders/" + row["id"]
                row.update(status="canceled", filled_qty="1")
                n = 1
            else:
                payload = json.loads(req.content)
                assert req.method == "POST" and req.url.path == "/v2/orders"
                assert (payload["side"], payload["qty"], payload["time_in_force"]) == (
                    "sell",
                    "2",
                    "cls",
                )
                row = payload | dict(
                    id=str(uuid4()),
                    asset_id=asset,
                    status="filled",
                    filled_qty="2",
                    updated_at=datetime.now(UTC).isoformat(),
                )
                native[payload["client_order_id"]] = row
                n = 2
            activities.append(
                dict(activities[0], id=str(uuid4()), order_id=row["id"], qty=str(n), side="sell")
            )
            raise httpx.ReadTimeout("exit accepted without acknowledgment")

        real_client = httpx.AsyncClient
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **opts: real_client(transport=httpx.MockTransport(broker_http), **opts),
        )
        for _ in range(4):
            await postfill_worker.cycle(sessions=sessions)
        assert exits == ["DELETE", "POST"]
        async with sessions() as db:
            closed = await receipt(db, user, ticket_id)
            assert (closed["state"], closed["exitReason"]) == ("CLOSED", "SESSION_20")
            assert closed["brokerOrderId"] == parent["id"]

        async def fail_reconcile(*_, **__):
            raise RuntimeError("test: unexpected reconciler failure")

        async def must_not_fund(*_, **__):
            pytest.fail("opened new work while reconciliation failed")

        monkeypatch.setattr(postfill_worker.engine, "reconcile", fail_reconcile)
        monkeypatch.setattr(postfill_worker, "consume_one", must_not_fund)
        await postfill_worker.cycle(sessions=sessions)
        async with sessions() as db:
            assert (
                await db.scalar(
                    text(
                        "select count(*) from alerts where alert_type='RECONCILIATION_CYCLE_FAILED'"
                    )
                )
                == 1
            )
            assert await db.scalar(text("select gate_status from trading_gates")) == "FROZEN"
        assert len(sends) == 2
        return
    if ready == "owner_review":
        import httpx, time, secrets
        from jose import jwt
        from app.main import create_app
        from app.database import get_db
        from app.models.ticket import EnrolledSigner
        from app.schemas.tickets import AuthorizeIn
        from app.services import ticket_service as ts

        api = create_app()

        async def unit():
            async with sessions.begin() as db:
                yield db

        api.dependency_overrides[get_db] = unit
        secret = secrets.token_hex(32)
        monkeypatch.setattr(settings, "DESK_ASSERTION_SECRET", secret)
        stamp = int(time.time())
        token = jwt.encode(
            dict(
                sub=user.id,
                scope=user.scope,
                mode="PAPER",
                iat=stamp,
                exp=stamp + 60,
                iss=settings.DESK_ISSUER,
                aud=settings.DESK_AUDIENCE,
            ),
            secret,
            algorithm="HS256",
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api),
            base_url="http://test",
            headers={"Authorization": "Bearer " + token},
        ) as c:

            async def request(key):
                return await c.post(
                    f"/api/v1/trading/watchlist/{sid}/tickets",
                    headers={"Idempotency-Key": key},
                    json={"accountId": "a", "signalRevision": 1},
                )

            before = await c.get("/api/v1/trading/accounts/a/order-review")
            assert (
                before.status_code == 200
                and before.json()["items"][0]["reasonCodes"][0] == "AWAITING_FUNDED_TICKET"
            )
            async with sessions() as check:
                assert await check.scalar(text("select count(*) from tickets")) == 0
            first, second = await asyncio.gather(request("owner-review"), request("owner-review"))
            assert first.status_code == second.status_code == 201, (first.text, second.text)
            reviewed = first.json()
            assert reviewed == second.json()
            queue = await c.get("/api/v1/trading/accounts/a/order-review")
            assert queue.status_code == 200, queue.text
            (item,) = queue.json()["items"]
            assert item["ticket"] == reviewed and item["disposition"] == "READY_TO_APPROVE"
            assert (await c.get("/api/v1/trading/accounts/b/order-review")).status_code == 409
        async with sessions.begin() as db:
            assert reviewed["instrumentId"] == asset and reviewed["state"] == "REVIEWABLE"
            assert not await jobs.consume_one(db, now)
            for table in ("ticket_claims", "managed_entries", "order_wal_events"):
                assert await db.scalar(text("select count(*) from " + table)) == 0
            db.add(
                EnrolledSigner(
                    key_id="review-key",
                    actor=user.id,
                    scope=user.scope,
                    public_key_hex=signer.public_key().public_bytes_raw().hex(),
                    expires_at=close,
                )
            )
            await db.flush()
            await ts.claim(
                db,
                reviewed["ticketId"],
                user.scope,
                user.id,
                "exact-review",
                AuthorizeIn(
                    expectedRevision=1,
                    grantKind="PAPER_SIGNATURE",
                    manifestDigest=reviewed["manifestDigest"],
                    enrolledKeyId="review-key",
                    signatureHex=signer.sign(reviewed["canonicalManifest"].encode()).hex(),
                ),
            )
            assert await db.scalar(text("select count(*) from managed_entries")) == 1
        return
    if ready == "sip_denied":
        from app.brokers import opening_quote

        async def denied(*args):
            raise HTTPException(503, {"error": "REALTIME_SIP_PERMISSION_REQUIRED"})

        monkeypatch.setattr(opening_quote, "read_opening", denied)
        with pytest.raises(HTTPException):
            await jobs.collect_and_publish(
                sessions,
                digest(["r", sid]),
                asset_id=asset,
                primary="N",
                risk_id="a",
                sector="TECH",
                fee=D("1.99"),
                policy_id="offline",
                observed_at=now,
                expires_at=close,
            )
        async with sessions.begin() as db:
            assert not await jobs.consume_one(db, close)
            row = (await db.get(ActivationRun, "r")).result["orderDecisions"][0]
            assert row["state"] == "BLOCKED" and row["reasonCodes"] == [
                "REALTIME_SIP_PERMISSION_REQUIRED"
            ]
            assert await db.scalar(text("select count(*) from tickets")) == 0
        return

    async def consume():
        async with sessions.begin() as db:
            return await jobs.consume_one(db, now if ready else close)

    assert sorted(await asyncio.gather(consume(), consume())) == [False, True]
    assert not await consume()
    async with sessions() as db:
        row = (await db.get(ActivationRun, "r")).result["orderDecisions"][0]
        assert row["state"] == ("TICKET_AUTHORIZED" if ready else "BLOCKED")
        if ready:
            assert row["ticketId"] == await db.scalar(text("select id from tickets"))
            assert await db.scalar(text("select proposed_shares from tickets")) == 3
            assert await db.scalar(text("select count(*) from managed_entries")) == 1
        else:
            assert row["reasonCodes"] == ["OPENING_PREFLIGHT_UNAVAILABLE"]
            assert await db.scalar(text("select count(*) from tickets")) == 0


@pytest.mark.parametrize("cross_account", [True, False])
async def test_competing_issuers_share_sector_and_cash_mutex(book, engine, cross_account):
    user, args = book
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def request(sig, acct):
        try:
            async with sessions.begin() as db:
                ticket = await issue(db, user, **args(sig, acct))
                return ticket.proposed_shares
        except HTTPException as e:
            return e.detail["error"]

    results = await asyncio.gather(request("a", "a"), request("b", "b" if cross_account else "a"))
    assert sorted(map(str, results)) == ["20", "CAPACITY_EXHAUSTED"]
    async with sessions.begin() as db:
        assert (
            await db.execute(
                text("SELECT count(*),sum(reserved_usd),sum(fee_usd) FROM reservations")
            )
        ).one() == (1, D("1660.60"), D("1.99"))
        assert (
            await db.scalar(text("SELECT count(*) FROM tickets WHERE manifest_digest IS NOT NULL"))
        ) == 1
        assert await db.scalar(text("SELECT count(*) FROM order_wal_events")) == 0


async def test_issuance_rolls_back_and_rejects_missing_settled_cash(book, engine):
    user, args = book
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as db:
        await issue(db, user, **args("a", "a"))
        await db.rollback()
    async with sessions.begin() as db:
        assert await db.scalar(text("SELECT count(*) FROM reservations")) == 0
        await db.execute(text("UPDATE risk_snapshots SET settled_cash_usd=NULL WHERE id='a'"))
        with pytest.raises(HTTPException) as err:
            await issue(db, user, **args("a", "a"))
        assert err.value.detail["error"] == "VERIFIED_FUNDED_CAPACITY_REQUIRED"


@pytest.mark.parametrize("pause", [True, False])
async def test_signed_cumulative_budget_consumed_once_and_rechecked_on_claim(
    book, engine, monkeypatch, pause
):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from app.brokers.fake import FakeBroker
    from app.models.strategy import StrategyActivation
    from app.services.activations import GrantApproval, approve, manifest
    from app.services.dispatch_service import dispatch_intent
    from app.services.funded_issuer import reserve_and_authorize
    from app.services.grant_budget import GrantReference

    user, args = book
    signer = Ed25519PrivateKey.generate()
    monkeypatch.setattr(
        settings, "STRATEGY_GRANT_PUBLIC_KEY", signer.public_key().public_bytes_raw().hex()
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions.begin() as db:
        a = StrategyActivation(
            id="active",
            scope=user.scope,
            account_id="a",
            actor=user.id,
            mode="PAPER",
            version="v1",
            revision=1,
            active=True,
            next_check=datetime.now(UTC),
            requested_limits={
                "maxOrderUsd": "300",
                "maxTotalUsd": "300",
                "maxOrders": 1,
                "maxExposureUsd": "900",
                "expiresAt": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            },
        )
        db.add(a)
        await db.flush()
        await approve(
            db,
            user,
            "a",
            GrantApproval(revision=1, signatureHex=signer.sign(manifest(a).encode()).hex()),
        )
        await db.execute(text("UPDATE risk_snapshots SET gross_exposure_usd=100 WHERE id='a'"))

    async def request(signal):
        try:
            async with sessions.begin() as db:
                t = await reserve_and_authorize(
                    db, user, **args(signal, "a"), grant_ref=GrantReference("active", 1, signal)
                )
                return t.id
        except HTTPException as e:
            return e.detail["error"]

    winners = await asyncio.gather(request("a"), request("b"))
    assert winners.count("GRANT_ORDER_COUNT_EXHAUSTED") == 1
    async with sessions.begin() as db:
        ticket_id, charge = (
            await db.execute(text("select ticket_id,charged_usd from strategy_grant_charges"))
        ).one()
        assert ticket_id in winners and charge == D("251.08")  # 3 × 83.03 + 1.99
        a = await db.get(StrategyActivation, "active")
        a.active = not pause
        leg_id = await db.scalar(text("SELECT id from ticket_legs"))
    broker = FakeBroker(lose_ack=True)
    if pause:
        with pytest.raises(HTTPException) as revoked:
            await dispatch_intent(leg_id, broker, user.scope, sessions=sessions)
        assert revoked.value.detail["error"] == "TICKET_GRANT_NO_LONGER_VALID"
        assert not broker.calls
    else:
        for _ in range(2):
            await dispatch_intent(leg_id, broker, user.scope, sessions=sessions)
        assert len(broker.calls) == 1
        assert (broker.calls[0].quantity, broker.calls[0].entry_tif, broker.calls[0].stop_tif) == (
            3,
            "DAY",
            "GTC",
        )
        async with sessions() as db:
            assert await db.scalar(text("select status from order_projections")) == "UNKNOWN"


@pytest.mark.parametrize(
    "exit_path",
    [
        "entry_only",
        "auction",
        "revoke_during_cancel",
        "stop_exit",
        "source_revoked",
        "day_lost_ack",
        "day_revoked",
        "day_stale_clock",
        "day_session_ended",
        "day_competing_order",
        "day_prewrite_revoked",
    ],
)
async def test_managed_partial_fills_recover_by_lookup_only(book, engine, monkeypatch, exit_path, request):
    """Real migrated ledger, independent sessions, no credentials or network."""
    from uuid import uuid4

    import httpx
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from app.brokers import alpaca_paper, postfill
    from app.models.strategy import StrategyActivation
    from app.services import postfill_engine as worker
    from app.services.activations import GrantApproval, approve, manifest
    from app.services.funded_issuer import reserve_and_authorize
    from app.services.grant_budget import GrantReference
    from app.services.trade_receipts import receipt

    user, args = book
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    day = exit_path.startswith("day_")
    if exit_path in {"entry_only", "auction", "revoke_during_cancel", "stop_exit"}:
        request.getfixturevalue("open_session_calendar")
    if day:
        from app.services import day_execution, day_gateway
        from app.research.decisions import digest

        frozen = worker.frozen_entry
        closing = datetime.now(UTC) + timedelta(minutes=30)

        def candidate(*args):
            t = frozen(*args)
            c = dict(
                profile=day_execution.PROFILE,
                instrumentId=t["asset"],
                symbol=t["symbol"],
                limitUsd=t["price"],
                stopUsd=t["stopPrice"],
                entryExpiresAt=t["expiresAt"],
                signalId="offline",
                exitTargetAt=(closing - timedelta(minutes=15)).isoformat(),
                sessionClose=closing.isoformat(),
            )
            return t | dict(dayCandidate=c | dict(termsDigest=digest(c)))

        monkeypatch.setattr(worker, "frozen_entry", candidate)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return closing - timedelta(minutes=20 if not due else 5)

        due = False
        monkeypatch.setattr(day_gateway, "datetime", Clock)
    signer = Ed25519PrivateKey.generate()
    monkeypatch.setattr(
        settings, "STRATEGY_GRANT_PUBLIC_KEY", signer.public_key().public_bytes_raw().hex()
    )
    async with sessions.begin() as db:
        a = StrategyActivation(
            id="managed",
            scope=user.scope,
            actor=user.id,
            mode="PAPER",
            version="v1",
            account_id="a",
            revision=1,
            active=True,
            next_check=datetime.now(UTC),
            requested_limits={
                "maxOrderUsd": "2000",
                "maxTotalUsd": "2000",
                "maxOrders": 1,
                "maxExposureUsd": "3000",
                "protectionPolicy": postfill.PROFILE,
                **(
                    {"timedExitPolicy": "CURRENT_GRANT_SESSION20_V1"}
                    if exit_path != "entry_only"
                    else {}
                ),
                "expiresAt": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            },
        )
        db.add(a)
        await db.flush()
        await approve(
            db,
            user,
            "a",
            GrantApproval(revision=1, signatureHex=signer.sign(manifest(a).encode()).hex()),
        )
        await db.execute(text("UPDATE risk_snapshots SET gross_exposure_usd=0"))
        ticket = await reserve_and_authorize(
            db, user, **args("a", "a"), grant_ref=GrantReference(a.id, 1, "event")
        )
        leg = await db.scalar(text("select leg_id from managed_entries"))
    monkeypatch.setattr(postfill, "enabled", lambda: None)
    if exit_path == "source_revoked":
        async with sessions.begin() as db:
            await db.execute(text("update scan_runs set stale=true"))
            await db.execute(text("update scan_runs set stale=false"))
            assert await db.scalar(text("select revoked from entry_releases"))
        with pytest.raises(HTTPException) as err:
            await worker.start_entry(leg, sessions=sessions)
        assert err.value.detail["error"] == "DISPATCH_RELEASE_MISSING_OR_REVOKED"
        async with sessions() as db:
            assert (
                await db.scalar(
                    text(
                        "select count(*) from order_wal_events where event_type='DISPATCH_STARTED'"
                    )
                )
                == 0
            )
        return
    rows, calls, fills = {}, [], []

    async def send(terms, *, prewrite=None):
        if prewrite:
            await prewrite()
        key = terms["clientId"]
        calls.append(key)
        assert key not in rows
        rows[key] = postfill.payload(terms) | dict(
            id=str(uuid4()),
            asset_id="a",
            filled_qty="0",
            status="new",
            updated_at=datetime.now(UTC).isoformat(),
        )
        raise httpx.ReadTimeout("lost acknowledgment")

    async def lookup(terms):
        return rows[terms["clientId"]].copy()

    async def read(path, *args, **kwargs):
        if path == "/positions":
            owned = D(rows[leg]["filled_qty"]) - sum(
                D(v["filled_qty"]) for v in rows.values() if v["side"] == "sell"
            )
            return [{"asset_id": "a", "side": "long", "qty": str(owned)}] if owned else []
        if path == "/orders":
            return [
                v.copy()
                for v in rows.values()
                if v["side"] == "sell" and v["status"] not in {"canceled", "filled"}
            ]
        if path == "/clock":
            return dict(
                is_open=True,
                next_close=closing.isoformat(),
                timestamp=(
                    datetime.now(UTC)
                    - timedelta(seconds=30 if exit_path == "day_stale_clock" else 0)
                ).isoformat(),
            )
        assert path == "/account/activities/FILL"
        return fills + fills  # duplicate execution notifications

    monkeypatch.setattr(postfill, "send", send)
    monkeypatch.setattr(postfill, "lookup", lookup)
    monkeypatch.setattr(alpaca_paper, "read", read)
    await worker.start_entry(leg, sessions=sessions)
    await worker.start_entry(leg, sessions=sessions)
    assert len(calls) == 1 and D(rows[leg]["qty"]) == 20
    if day:
        import asyncio
        import json

        writes = []

        async def authority(db, e, ticket, activation):
            return "offline-day-release"

        async def identity(account):
            assert account == "a"

        async def respond(req):
            assert req.url.host == "paper-api.alpaca.markets"
            # An independent connection can already see the claim even if the process dies here.
            async with sessions() as db:
                assert await db.scalar(text("select count(*) from auction_attempts")) == 1 + len(
                    writes
                )
            writes.append(req.method)
            if req.method == "DELETE":
                r = next(v for v in rows.values() if v["id"] == req.url.path.split("/")[-1])
                n, side = (3, "buy") if r is rows[leg] else (1, "sell")
                r.update(
                    status="partially_filled" if side == "buy" else "canceled", filled_qty=str(n)
                )
            else:
                wire = json.loads(req.content)
                assert (wire["side"], wire["type"], wire["time_in_force"], wire["qty"]) == (
                    "sell",
                    "market",
                    "day",
                    "2",
                )
                r = rows[wire["client_order_id"]] = wire | dict(
                    id=str(uuid4()), asset_id="a", filled_qty="2", status="filled"
                )
                n, side = 2, "sell"
            fills.append(
                dict(
                    id=str(uuid4()),
                    order_id=r["id"],
                    activity_type="FILL",
                    side=side,
                    symbol="EX",
                    qty=str(n),
                    price="82",
                    transaction_time=datetime.now(UTC).isoformat(),
                )
            )
            raise httpx.ReadTimeout("accepted; acknowledgment lost")

        real = httpx.AsyncClient
        monkeypatch.setattr(
            httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(respond), **kw)
        )
        monkeypatch.setattr(alpaca_paper, "identity", identity)
        await worker.reconcile(leg, sessions=sessions)
        assert not writes  # even an existing signed session-20 grant is insufficient
        monkeypatch.setattr(day_gateway, "qualified_day_endorsement", authority)
        await asyncio.gather(*(worker.reconcile(leg, sessions=sessions) for _ in range(2)))
        if exit_path == "day_stale_clock":
            await worker.reconcile(leg, sessions=sessions)
            assert not writes
            return
        assert writes == ["DELETE"]
        # Parent cancellation is not terminal. Fresh worker sessions protect the intervening fill.
        restart = async_sessionmaker(engine, expire_on_commit=False)
        for _ in range(2):
            await worker.reconcile(leg, sessions=restart)
        assert writes == ["DELETE"] and len(calls) == 2 and rows[calls[1]]["qty"] == "3"
        rows[leg]["status"] = "canceled"
        due = True
        if exit_path == "day_competing_order":
            rows["outside"] = rows[calls[1]] | dict(id=str(uuid4()))
            await worker.reconcile(leg, sessions=restart)
            assert writes == ["DELETE"] and rows[calls[1]]["status"] == "new"
            return
        if exit_path == "day_prewrite_revoked":

            async def pause_at_identity(account):
                async with sessions.begin() as db:
                    (await db.get(StrategyActivation, "managed")).active = False

            monkeypatch.setattr(alpaca_paper, "identity", pause_at_identity)
            await worker.reconcile(leg, sessions=restart)
            await worker.reconcile(leg, sessions=restart)
            assert writes == ["DELETE"] and rows[calls[1]]["status"] == "new"
            return
        if exit_path == "day_session_ended":
            monkeypatch.setattr(Clock, "now", classmethod(lambda cls, tz=None: closing))
            await worker.reconcile(leg, sessions=restart)
            assert writes == ["DELETE"] and rows[calls[1]]["status"] == "new"
            return
        await worker.reconcile(leg, sessions=restart)
        assert writes == ["DELETE", "DELETE"]
        revoked = exit_path == "day_revoked"
        if revoked:
            async with sessions.begin() as db:
                (await db.get(StrategyActivation, "managed")).active = False
        await asyncio.gather(*(worker.reconcile(leg, sessions=restart) for _ in range(2)))
        await worker.reconcile(leg, sessions=restart)
        assert writes == (["DELETE", "DELETE"] if revoked else ["DELETE", "DELETE", "POST"])
        async with sessions() as db:
            result = await receipt(db, user, ticket.id)
            if revoked:
                assert "FREEZE_AUTHORITY_REQUIRED" in result["reasonCodes"]
            else:
                assert result["state"] == "CLOSED" and result["exitReason"] == "DAY_15M"
        return
    for n, total in [(3, 3), (17, 20)]:
        stamp = datetime.now(UTC).isoformat()
        rows[leg].update(
            status="filled" if total == 20 else "partially_filled",
            filled_qty=str(total),
            updated_at=stamp,
        )
        fills.append(
            dict(
                id=f"exec-{n}",
                order_id=rows[leg]["id"],
                activity_type="FILL",
                side="buy",
                symbol="EX",
                qty=str(n),
                price="82",
                transaction_time=stamp,
            )
        )
        await worker.reconcile(leg, sessions=sessions)
        async with sessions() as db:
            assert (await receipt(db, user, ticket.id))["protectionStatus"] != "CONFIRMED"
            assert await db.scalar(text("SELECT gate_status FROM trading_gates")) == "FROZEN"
        for _ in range(2):
            await worker.reconcile(leg, sessions=sessions)
        async with sessions() as db:
            result = await receipt(db, user, ticket.id)
            assert result["protectionStatus"] == "CONFIRMED"
            assert D(result["verifiedFilledUnits"]) == total
    assert len(calls) == 3
    assert [
        (D(rows[k]["qty"]), rows[k]["time_in_force"], D(rows[k]["stop_price"])) for k in calls[1:]
    ] == [(3, "gtc", D("75.80")), (17, "gtc", D("75.80"))]
    if exit_path == "stop_exit":
        for i in (1, 2):
            stop = rows[calls[i]]
            stamp = datetime.now(UTC).isoformat()
            stop.update(status="filled", filled_qty=stop["qty"], updated_at=stamp)
            fills.append(
                dict(
                    fills[0],
                    id=f"exit-{i}",
                    side="sell",
                    order_id=stop["id"],
                    qty=stop["qty"],
                    price="75.25",
                    transaction_time=stamp,
                )
            )
            await worker.reconcile(leg, sessions=sessions)
            async with sessions() as db:
                r = await receipt(db, user, ticket.id)
                if i == 1:
                    assert r["state"] != "CLOSED" and r["protectionStatus"] == "CONFIRMED"
                else:
                    assert (r["state"], r["exitReason"]) == ("CLOSED", "STOP")
                    assert set(r["legs"][0]["evidenceRefs"]) == {rows[k]["id"] for k in calls[1:]}
                    assert (
                        r["reservationStatus"] == "RETAINED" and r.get("realizedNetPnlUsd") is None
                    )
        await worker.reconcile(leg, sessions=sessions)
        fills.pop()  # Lost execution evidence invalidates a previous closed projection.
        await worker.reconcile(leg, sessions=sessions)
        async with sessions() as db:
            r = await receipt(db, user, ticket.id)
            assert r["state"] != "CLOSED" and "ORDER_OBSERVATION_UNKNOWN" in r["reasonCodes"]
        assert len(calls) == 3
        return
    async with sessions.begin() as db:
        await db.execute(text("UPDATE order_projections SET updated_at=now()-interval '1 hour'"))
        stale = await receipt(db, user, ticket.id)
        assert (
            stale["protectionStatus"] == "UNCONFIRMED"
            and "STOP_OBSERVATION_STALE" in stale["reasonCodes"]
        )
    rows[calls[1]]["status"] = "pending_new"
    await worker.reconcile(leg, sessions=sessions)
    async with sessions() as db:
        assert (await receipt(db, user, ticket.id))["protectionStatus"] == "PARTIAL"
    rows[calls[1]]["status"] = "new"
    # A same-quantity outside round trip leaves the reported position unchanged.
    foreign = dict(fills[0], id="manual-fill", order_id=str(uuid4()), side="sell")
    fills.extend((foreign, dict(foreign, id="manual-buy", order_id=str(uuid4()), side="buy")))
    await worker.reconcile(leg, sessions=sessions)
    async with sessions() as db:
        assert (await receipt(db, user, ticket.id))["protectionStatus"] == "UNCONFIRMED"
    del fills[-2:]
    fills[0]["price"] = "81.50"  # corrected native execution under the original ID
    await worker.reconcile(leg, sessions=sessions)
    async with sessions() as db:
        assert "STOP_OWNERSHIP_CONFLICT" in (await receipt(db, user, ticket.id))["reasonCodes"]
    fills[0]["price"] = "82"
    # At session 20, protected lots stay working both with an entry-only
    # signature and after the owner pauses the originating activation.
    from app.services import timed_exit_review

    monkeypatch.setattr(timed_exit_review, "review", lambda *_: "SESSION_20_REVIEW_REQUIRED")
    if exit_path != "entry_only":
        # Offline broker conformance fixture; committed signed grant and actual
        # managed-worker dispatch, with only broker I/O and session window substituted.
        from app.services import auction_gateway

        now = datetime.now(UTC)
        closing = now + timedelta(minutes=15)
        monkeypatch.setattr(timed_exit_review, "session_twenty", lambda _: closing)
        monkeypatch.setattr(
            auction_gateway,
            "qualified_window",
            lambda *_: (
                now - timedelta(minutes=1),
                closing - timedelta(minutes=10),
                "offline-only",
            ),
        )

        async def identity(account):
            assert account == "a"

        monkeypatch.setattr(alpaca_paper, "identity", identity)
        writes = []

        async def respond(req):
            import json

            assert req.url.host == "paper-api.alpaca.markets"
            writes.append(req.method)
            if req.method == "DELETE":
                raw = next(r for r in rows.values() if r["id"] == req.url.path.split("/")[-1])
                raw["status"] = "canceled"
                if len(writes) == 1:
                    raw["filled_qty"] = "2"
                    fills.append(
                        dict(
                            fills[0],
                            order_id=raw["id"],
                            id="race-fill",
                            side="sell",
                            qty="2",
                            price="75",
                        )
                    )
            else:
                assert req.method == "POST" and req.url.path == "/v2/orders"
                wire = json.loads(req.content)
                assert (wire["qty"], wire["type"], wire["time_in_force"], wire["side"]) == (
                    "18",
                    "market",
                    "cls",
                    "sell",
                )
                raw = wire | dict(
                    id=str(uuid4()),
                    asset_id="a",
                    filled_qty="18",
                    status="filled",
                    updated_at=now.isoformat(),
                )
                rows[wire["client_order_id"]] = raw
                fills.append(
                    dict(
                        fills[0],
                        order_id=raw["id"],
                        id="close-fill",
                        side="sell",
                        qty="18",
                        price="85",
                    )
                )
            raise httpx.ReadTimeout("accepted; ACK lost")

        real_client = httpx.AsyncClient
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **kw: real_client(transport=httpx.MockTransport(respond), **kw),
        )
        await worker.reconcile(leg, sessions=sessions)
        assert writes == ["DELETE"]
        if exit_path == "revoke_during_cancel":
            async with sessions.begin() as db:
                (await db.get(StrategyActivation, "managed")).active = False
        for _ in range(4):
            await worker.reconcile(leg, sessions=sessions)
        expected = (
            ["DELETE"] if exit_path == "revoke_during_cancel" else ["DELETE", "DELETE", "POST"]
        )
        assert writes == expected
        async with sessions() as db:
            result = await receipt(db, user, ticket.id)
            assert await db.scalar(text("select count(*) from auction_attempts")) == len(expected)
            reason = (
                "EXIT_CURRENT_GRANT_REQUIRED"
                if exit_path == "revoke_during_cancel"
                else "CLS_CLOSED"
            )
            assert reason in result["reasonCodes"]
            if exit_path == "auction":
                assert result["state"] == "CLOSED" and result["exitReason"] == "SESSION_20"
        return
    await worker.reconcile(leg, sessions=sessions)
    async with sessions.begin() as db:
        assert "EXIT_TIMED_SCOPE_REQUIRED" in (await receipt(db, user, ticket.id))["reasonCodes"]
        (await db.get(StrategyActivation, "managed")).active = False
    await worker.reconcile(leg, sessions=sessions)
    async with sessions() as db:
        obs = await receipt(db, user, ticket.id)
        assert "EXIT_CURRENT_GRANT_REQUIRED" in obs["reasonCodes"]
        assert obs["protectionStatus"] == "CONFIRMED"
    rows[leg]["id"] = str(uuid4())
    await worker.reconcile(leg, sessions=sessions)
    async with sessions() as db:
        assert (await receipt(db, user, ticket.id))["protectionStatus"] == "UNCONFIRMED"
        assert await db.scalar(text("SELECT count(*) FROM alerts WHERE severity='CRITICAL'")) >= 1
    assert len(calls) == 3
