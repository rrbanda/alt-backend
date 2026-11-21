import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import settings
from app.models.account import Account
from app.services import activations as act
from tests.research.test_session_scans import batch


def test_exchange_clock_handles_holiday_and_short_session():
    day, next_at = act.slot(datetime(2026, 11, 26, 20, tzinfo=UTC), act.scanner.VERSION)
    assert day.isoformat() == "2026-11-25"
    assert next_at == datetime(2026, 11, 27, 18, 15, tzinfo=UTC)


async def test_account_selection_two_runs_restart_grant_and_failure(engine, tmp_path, monkeypatch):
    key = Ed25519PrivateKey.generate()
    now = datetime(2026, 5, 6, 22, tzinfo=UTC)
    monkeypatch.setattr(act, "utcnow", lambda: now)
    for k, v in {
        "PEAD_SCAN_ARCHIVE": str(tmp_path),
        "ENVIRONMENT": "test",
        "INSTALLATION_ID": "schedule",
        "OWNER_SUBJECT": "owner",
        "STRATEGY_GRANT_PUBLIC_KEY": key.public_key().public_bytes_raw().hex(),
    }.items():
        monkeypatch.setattr(settings, k, v)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    user = SimpleNamespace(id="owner", scope=settings.gate_scope)
    data = batch()
    (tmp_path / "2026-05-06.json").write_text(json.dumps(data))
    async with factory.begin() as db:
        for id in ["A", "B"]:
            db.add(Account(id=id, scope=user.scope, name=id, type="TAXABLE"))
        await db.flush()
        cmd = act.Change(
            strategyVersion=act.scanner.VERSION,
            enabled=True,
            expectedRevision=0,
            requestedLimits=act.PaperLimits(
                maxOrderUsd="100",
                maxTotalUsd="500",
                maxExposureUsd="200",
                maxOrders=5,
                expiresAt=datetime.now(UTC) + timedelta(days=1),
            ),
        )
        selected = await act.change(db, user, "A", cmd)
    async with factory.begin() as db:
        with pytest.raises(HTTPException) as invalid:
            await act.approve(db, user, "A", act.GrantApproval(revision=1, signatureHex="00" * 64))
        assert invalid.value.status_code == 403
        signed = await act.approve(
            db,
            user,
            "A",
            act.GrantApproval(
                revision=1, signatureHex=key.sign(selected["canonicalGrant"].encode()).hex()
            ),
        )
        assert signed["executionStatus"] == "QUALIFICATION_REQUIRED"

    async def work(at):
        async with factory.begin() as db:
            return await act.process_one(db, at)

    assert sorted(await asyncio.gather(work(now), work(now))) == [False, True]
    async with factory.begin() as db:
        a = await act.selected(db, user, "A")
        assert await act.selected(db, user, "B") is None
        first = await act.watchlist(db, a, None)
        assert first["items"][0]["symbol"] == "A"
    now += timedelta(days=1)
    assert await work(now)  # Missing session file is a failed observation.
    async with factory.begin() as db:
        failed = await act.watchlist(db, await act.selected(db, user, "A"), None)
        assert failed["scanStatus"] == "FAILED" and failed["items"] == first["items"]
        assert failed["strategyResult"]["outcome"] == "UNAVAILABLE"
        assert failed["strategyResult"]["matched"] is None
        assert failed["strategyResult"]["itemsScanId"] == first["strategyResult"]["itemsScanId"]
        assert failed["strategyResult"]["session"] != failed["strategyResult"]["itemsSession"]

    # New session, same instrument and a second match. Never issue from research.
    def shift(obj):
        if isinstance(obj, list):
            return [shift(x) for x in obj]
        if isinstance(obj, dict):
            return {k: shift(v) for k, v in obj.items()}
        if isinstance(obj, str) and "T" in obj:
            try:
                return (datetime.fromisoformat(obj) + timedelta(days=1)).isoformat()
            except ValueError:
                pass
        return obj

    data = shift(data)
    data["session"] = "2026-05-07"
    data["events"].append(data["events"][0] | {"symbol": "B", "instrument": "second"})
    (tmp_path / "2026-05-07.json").write_text(json.dumps(data))
    assert await work(now + timedelta(minutes=6))
    async with factory.begin() as db:
        a = await act.selected(db, user, "A")
        rows = (await db.scalars(act.runs(a).order_by(act.ActivationRun.session))).all()
        assert len(rows) == 2
        assert rows[-1].result["persisted"] == [data["events"][0]["instrument"]]
        assert rows[-1].result["added"] == ["second"]
        assert all(s["state"] == "BLOCKED" for s in rows[-1].result["orderDecisions"])
        assert len((await act.watchlist(db, a, None))["items"]) == 2
        paused = await act.change(
            db, user, "A", cmd.model_copy(update={"enabled": False, "expectedRevision": 1})
        )
        assert not paused["enabled"] and paused["canonicalGrant"] is None
    assert not await work(now + timedelta(days=1))
