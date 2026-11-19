import json
from datetime import datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import settings
from app.research.decisions import POLICY, digest
from app.research.register_study import Study, register
from app.services.session_scan import ID, VERSION
from app.services.trial_registry import Request, queue, scoped
from examples.decision_packets import trading


async def test_three_window_pipeline_and_one_use_holdout(engine, tmp_path, monkeypatch):
    pytest.importorskip("nautilus_trader")
    from pathlib import Path

    from app.research import trial_worker as worker

    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(worker, "async_session_factory", factory)
    for k, v in dict(
        INSTALLATION_ID="window-test",
        ENVIRONMENT="test",
        PEAD_RESEARCH_ARCHIVE=str(tmp_path),
        ALPACA_KEY_ID="",
        ALPACA_SECRET_KEY="",
    ).items():
        monkeypatch.setattr(settings, k, v)
    ticks = json.loads(Path("examples/replay-quotes.json").read_text())

    def shifted(obj, days):
        if isinstance(obj, list):
            return [shifted(x, days) for x in obj]
        if isinstance(obj, dict):
            return {k: shifted(v, days) for k, v in obj.items()}
        if isinstance(obj, str) and "T" in obj:
            try:
                return (datetime.fromisoformat(obj) + timedelta(days=days)).isoformat()
            except ValueError:
                pass
        return obj

    user = SimpleNamespace(scope=settings.gate_scope)
    windows = []
    for i, phase in enumerate(["DEVELOPMENT", "WALK_FORWARD", "LOCKED_HOLDOUT"]):
        samples = [
            {"packet": trading(p1=True) | {"instrument": name}, "ticks": ticks}
            for name in ["ZZZ", "AAA"]
        ]
        raw = json.dumps({"samples": shifted(samples, 7 * i)}).encode()
        h = sha256(raw).hexdigest()
        (tmp_path / (h + ".json")).write_bytes(raw)
        start = datetime.fromisoformat(samples[0]["packet"]["asOf"]).date() + timedelta(days=7 * i)
        windows.append(
            dict(datasetDigest=h, phase=phase, start=start, end=start + timedelta(days=1))
        )
    policy = digest(POLICY["PEAD"])
    manifest = Study(
        studyId="locked",
        strategyVersion=VERSION,
        parameterDigest=policy,
        sourceEvidenceRef="fixture",
        windows=windows,
    )
    async with factory.begin() as db:
        await register(db, manifest)

    def req(i):
        w = windows[i]
        return Request(
            strategyVersion=VERSION,
            parameterDigest=policy,
            datasetDigest=w["datasetDigest"],
            trialRegistryId=f"locked:{i + 1}",
            window=w["phase"],
        )

    for attempt in [
        req(2),
        req(2).model_copy(update={"window": "DEVELOPMENT", "trialRegistryId": "renamed"}),
    ]:
        async with factory.begin() as db:
            with pytest.raises(HTTPException) as err:
                await queue(db, user, ID, attempt)
            assert err.value.status_code == 409
    for i in range(3):
        async with factory.begin() as db:
            accepted = await queue(db, user, ID, req(i))
        await worker.process_one()
        async with factory.begin() as db:
            result = await queue(db, user, ID, req(i))
            assert result["status"] == "COMPLETE" and result["runId"] == accepted["runId"]
            rows = (await db.scalars(scoped(user))).all()
            assert len(rows) == i + 1
            job = next(x for x in rows if x.id == result["runId"])
            assert job.report["lockedHoldout"] == (i == 2)
            window = job.report["windows"][0]
            assert window["events"] == 2 and window["signals"] == 2 and window["trades"] == 1
            assert (
                window["netPnlUsd"] is None and job.report["assignedStatus"] == "INSUFFICIENT_DATA"
            )
            selected = next(x for x in job.trace["events"] if x["status"] == "SIMULATED")
            assert selected["instrument"] == "AAA" and float(selected["netRealizedUsd"]) == -268.5
    async with factory.begin() as db:
        with pytest.raises(ValueError, match="overlap"):
            await register(db, manifest.model_copy(update={"studyId": "second"}))
