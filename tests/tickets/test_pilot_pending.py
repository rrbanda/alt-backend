"""Delayed activation with two DB sessions, a direct control login and a fixture signer."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import rfc8785
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.models.ticket import EnrolledSigner
from app.research.decisions import digest
from app.services import auto_ranked_pilot as pilot
from app.services import pilot_pending as pending


@pytest.mark.parametrize("local", [False, True])
async def test_pending_is_not_executable_and_is_single_use(engine, db, monkeypatch, local):
    scope, desk, n = "paper:local-strategy-shadow", "fixture-desk", str(uuid4())[:-4] + "7e7f"
    issued = datetime.now(UTC) - timedelta(seconds=1)
    for k, v in dict(
        MOMENTUM_STANDING_PAPER=True,
        MOMENTUM_PAPER_AUTO=False,
        PAPER_AUTO_APPROVE=False,
        ENVIRONMENT="paper",
        INSTALLATION_ID="local-strategy-shadow",
        TRADING_MODE="PAPER",
        BOT_MODE="DISABLED",
        OWNER_SUBJECT="fixture",
        MOMENTUM_VALIDATION_ACCOUNT_ID=n,
        PAPER_EXECUTOR_IMAGE="sha256:" + "a" * 64,
    ).items():
        monkeypatch.setattr(settings, k, v)
    key = None if local else Ed25519PrivateKey.generate()
    await db.execute(
        text("""insert into accounts(id,scope,type,name,sync_status,provider,method,
                    broker_account_ref)
                values(:d,:s,'TAXABLE','fixture','SYNCED','ALPACA','BROKER_READ',:n)"""),
        dict(d=desk, s=scope, n=n),
    )
    await db.execute(
        text(
            """insert into standing_sleeves values(:s,:d,:n,
                '{"allocation":"25000","externalAssets":[]}')"""
        ),
        dict(s=scope, d=desk, n=n),
    )
    await db.execute(
        text("""insert into trading_gates(id,environment,installation_id,gate_status,updated_at)
                values(1,'paper','local-strategy-shadow','FROZEN',now())""")
    )
    if key:
        db.add(
            EnrolledSigner(
                key_id="test",
                scope=scope,
                actor="fixture",
                public_key_hex=key.public_key().public_bytes_raw().hex(),
                expires_at=issued + timedelta(days=1),
            )
        )
    roles = ["alt_paper_control", "alt_paper_reader", "alt_paper_executor"]
    for r in roles:
        await db.execute(text(f"create role {r} login noinherit password 'fixture'"))
    for file in ("standing_control_acl.sql", "pilot_pending_acl.sql","protected_legacy_acl.sql","validation_once_acl.sql"):
        for sql in Path("scripts", file).read_text().split(";"):
            if sql.strip():
                await db.execute(text(sql))
    await db.commit()
    e = create_async_engine(engine.url.set(username="alt_paper_control", password="fixture"))
    factory = async_sessionmaker(e)
    from scripts import pilot_eligibility

    monkeypatch.setattr(pilot_eligibility, "async_session_factory", factory)
    try:
        assert await pilot_eligibility.step(desk) == {"state": "DISABLED"}
        hold = {
            "account": n,
            "ticket": "original",
            "cashHoldUsd": "350.88",
            "plannedRiskHoldUsd": "16.68",
        }
        monkeypatch.setattr(pilot, "original_hold", AsyncMock(return_value=hold))
        async with factory.begin() as d:
            unsigned = await pending.review(
                d,
                desk,
                issued,
                "infinity" if local else (issued + timedelta(hours=2)).isoformat(),
                local=local,
            )
            if local:
                body = unsigned
                assert body["ownerConsent"] == pending.LOCAL and "ownerSignature" not in body
                with pytest.raises(ValueError, match="PENDING_POLICY_CHANGED"):
                    await pending.accept(
                        d, body | {"pilotLimits": dict(slots=2)}, issued, host_uid=501
                    )
            else:
                sig = {"keyId": "test", "signature": key.sign(rfc8785.dumps(unsigned)).hex()}
                body = unsigned | {"ownerSignature": sig}
                with pytest.raises(HTTPException):
                    await pending.accept(
                        d,
                        body | {"ownerSignature": sig | {"signature": "00" * 64}},
                        issued,
                        host_uid=501,
                    )
            assert await d.scalar(text("select count(*) from pilot_pending_consents")) == 0
            if local:
                from scripts.paper_admin import perform

                with pytest.raises(ValueError, match="EXACT_LOCAL_REVIEW_REQUIRED"):
                    await perform(
                        d, "accept-local-review", desk, 501, local_review=body, review_ref="0" * 64
                    )
                result = await perform(
                    d, "accept-local-review", desk, 501, local_review=body, review_ref=digest(body)
                )
                ref = result["pendingConsent"]
            else:
                ref = await pending.accept(d, body, issued, host_uid=501)
            assert ref == digest(body)
        assert await db.scalar(text("select count(*) from pilot_pending_consents")) == 1
        assert await db.scalar(text("select count(*) from standing_grants")) == 0
        await db.commit()
        later = issued + timedelta(minutes=10)
        async with factory.begin() as d:
            if local:
                await pending.require_pending(d, body, ref, issued + timedelta(days=3))
            else:
                with pytest.raises(ValueError):
                    await pending.require_pending(d, body, ref, issued + timedelta(hours=3))
            with monkeypatch.context() as mp:
                mp.setattr(settings, "PAPER_EXECUTOR_IMAGE", "sha256:" + "b" * 64)
                with pytest.raises(ValueError):
                    await pending.require_pending(d, body, ref, later)
        # The broker/SPY evidence layer has its own real-chain tests. Here
        # inject changing eligibility; signing, grant creation, and persistence are real.
        monkeypatch.setattr(pilot, "terminal", AsyncMock(side_effect=ValueError("SPY_OPEN")))
        with pytest.raises(ValueError, match="SPY_OPEN"):
            await pending.activate(ref, sessions=factory, clock=lambda: later)
        with pytest.raises(ValueError):
            await pending.grant.active(db, scope, desk, n, later, grant_id=ref)
        assert await db.scalar(text("select count(*) from standing_grants")) == 0
        await db.commit()
        snap = dict(native=n, reconciled=True, at=later)
        monkeypatch.setattr(pending, "account_sample", AsyncMock(return_value=snap))
        monkeypatch.setattr(pilot, "terminal", AsyncMock(return_value=()))
        monkeypatch.setattr(pilot, "corroborate", AsyncMock(return_value=snap))
        monkeypatch.setattr(
            pilot, "admission", AsyncMock(side_effect=ValueError("PAIR_CASH_MISMATCH"))
        )
        with pytest.raises(ValueError, match="PAIR_CASH_MISMATCH"):
            await pending.activate(ref, sessions=factory, clock=lambda: later)
        monkeypatch.setattr(pilot, "admission", AsyncMock(return_value="fixture-flat"))
        assert await pending.activate(ref, sessions=factory, clock=lambda: later) == "ACTIVATED"
        assert (
            await pending.activate(ref, sessions=factory, clock=lambda: later) == "ALREADY_CONSUMED"
        )
        assert (
            await db.scalar(text("select count(*) from standing_grants where id=:r"), {"r": ref})
            == 1
        )
        if local:
            assert (await pending.grant.active(db, scope, desk, n, later, grant_id=ref))[
                "id"
            ] == ref
            # A new process must distinguish a durable pause from a stopped
            # epoch. Neither may contact the broker or restart entry.
            async with factory.begin() as ctl:
                await perform(ctl, "pause-entries", desk, 501)
            assert await pilot_eligibility.step(desk) == {"state": "PAUSED"}
            from app.models.momentum_worker import MomentumRunPosition, MomentumWrite

            plan = {"standingGrant": ref, "account": n, "automation": pilot.VERSION}
            db.add(
                MomentumRunPosition(
                    id="test-owned",
                    scope=scope,
                    account_id=desk,
                    terms={"plan": plan},
                    state="ENTRY_PENDING",
                )
            )
            await db.commit()
            assert await pilot_eligibility.step(desk) == {"state": "PAUSED"}
            db.add(
                MomentumWrite(
                    id="test-entry-claim", position_id="test-owned", command={"kind": "ENTRY"}
                )
            )
            await db.commit()
            assert await pilot_eligibility.step(desk) == {"state": "PAUSED", "recoveryRef": ref}
            with pytest.raises(ValueError, match="PENDING_CONSENT_NOT_CURRENT"):
                await pending.grant.active(db, scope, desk, n, later, grant_id=ref)
        await db.execute(text("update trading_gates set gate_status='FROZEN' where id=1"))
        await db.commit()
        assert await pilot_eligibility.step(desk) == (
            {"state": "DISABLED", "recoveryRef": ref} if local else {"state": "DISABLED"}
        )
        assert (
            await pending.grant.active(db, scope, desk, n, later, for_entry=False, grant_id=ref)
        )["id"] == ref
        with pytest.raises(ValueError, match="STANDING_GATE_OR_ACCOUNT_CHANGED"):
            await pending.grant.active(db, scope, desk, n, later, grant_id=ref)
        if local:
            await db.execute(
                text("update momentum_run_positions set state='CLOSED' where id='test-owned'")
            )
            await db.commit()
            assert await pilot_eligibility.step(desk) == {"state": "DISABLED"}
        with pytest.raises(ValueError, match="STANDING_GATE_OR_ACCOUNT_CHANGED"):
            if local:
                assert (
                    await pending.activate(ref, sessions=factory, clock=lambda: later) == "PAUSED"
                )
                await pending.grant.pinned(db, scope, desk, n, pilot_epoch=body["generation"])
            else:
                await pending.activate(ref, sessions=factory, clock=lambda: later)
    finally:
        await e.dispose()
        await db.rollback()
        for r in roles:
            await db.execute(text("drop owned by " + r))
            await db.execute(text("drop role " + r))
        await db.commit()
