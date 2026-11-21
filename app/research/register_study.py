"""Operator-only preregistration, before evaluating any dataset in the study."""

import asyncio
import sys
from datetime import date
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import Field, model_validator
from sqlalchemy import func, select

from app.config import settings
from app.database import async_session_factory
from app.models.backtest import RegisteredWindow, ResearchTrial
from app.research import sec_yoy
from app.research.decisions import POLICY, Frozen, digest
from app.services.session_scan import VERSION
from app.services.trial_registry import Hash


class Window(Frozen):
    phase: Literal["DEVELOPMENT", "WALK_FORWARD", "LOCKED_HOLDOUT"]
    start: date
    end: date
    datasetDigest: Hash


class Study(Frozen):
    studyId: str = Field(pattern=r"^[A-Za-z0-9_-]{1,100}$")
    strategyVersion: Literal[
        "STRAT-001-PEAD.reference-v1",
        "STRAT-002-SEC-EPS-YOY.reference-v1",
        "STRAT-002-SEC-EPS-YOY.basic-iex-v1",
        "STRAT-003-ORB.iex-v2",
    ]
    parameterDigest: Hash
    sourceEvidenceRef: str = Field(min_length=1, max_length=256)
    windows: list[Window] = Field(min_length=3, max_length=50)

    @model_validator(mode="after")
    def ordered(self):
        w = self.windows
        if (
            [x.phase for x in w]
            != ["DEVELOPMENT", *(["WALK_FORWARD"] * (len(w) - 2)), "LOCKED_HOLDOUT"]
            or any(x.end < x.start for x in w)
            or any(y.start <= x.end for x, y in zip(w, w[1:]))
            or len({x.datasetDigest for x in w}) != len(w)
        ):
            raise ValueError(
                "Require distinct, ordered development, validation and final holdout windows"
            )
        from app.research.sec_basic_entry import POLICY as BASIC
        from app.research.sec_portfolio import POLICY as COSTED
        from app.services.day_execution import STUDY_POLICY

        accepted = (
            {digest(POLICY["PEAD"])}
            if self.strategyVersion == VERSION
            else {digest(STUDY_POLICY)}
            if self.strategyVersion == STUDY_POLICY["selection"]
            else {digest(BASIC)}
            if self.strategyVersion == sec_yoy.BASIC_VERSION
            else {digest(sec_yoy.EVENT_POLICY), digest(COSTED)}
        )
        if self.parameterDigest not in accepted:
            raise ValueError("Policy does not match this evaluator")
        return self


async def lock_registry(db, scope, mode):
    await db.execute(
        select(
            func.pg_advisory_xact_lock(
                func.hashtextextended("research-registry:" + scope + ":" + mode, 0)
            )
        )
    )


async def register(db, study):
    scope, mode = settings.gate_scope, settings.TRADING_MODE.value
    await lock_registry(db, scope, mode)
    manifest = study.model_dump(mode="json")
    existing = (
        await db.scalars(
            select(RegisteredWindow).where(
                RegisteredWindow.scope == scope, RegisteredWindow.mode == mode
            )
        )
    ).all()
    historical = (
        await db.scalars(
            select(ResearchTrial.registry_id).where(
                ResearchTrial.scope == scope, ResearchTrial.mode == mode
            )
        )
    ).all()
    if set(historical) - {w.registry_id for w in existing}:
        raise ValueError("Use an isolated study scope: unregistered trial history is present")
    for w in study.windows:
        for old in existing:
            if "LOCKED_HOLDOUT" in (w.phase, old.phase) and (
                w.start <= date.fromisoformat(old.terms["end"])
                and date.fromisoformat(old.terms["start"]) <= w.end
            ):
                raise ValueError("Previously assigned holdout period overlaps this registration")
    previous = None
    for i, w in enumerate(study.windows):
        name = f"{study.studyId}:{i + 1}"
        old = await db.scalar(
            select(ResearchTrial.id).where(
                ResearchTrial.scope == scope,
                ResearchTrial.mode == mode,
                (ResearchTrial.terms["datasetDigest"].as_string() == w.datasetDigest)
                | (ResearchTrial.registry_id == name),
            )
        )
        if old:
            raise ValueError("Dataset or name was used before registration")
        db.add(
            RegisteredWindow(
                id=str(uuid4()),
                scope=scope,
                mode=mode,
                registry_id=name,
                phase=w.phase,
                dataset=w.datasetDigest,
                terms=dict(
                    **w.model_dump(mode="json"),
                    previous=previous,
                    parameterDigest=study.parameterDigest,
                    studyDigest=digest(manifest),
                    sourceEvidenceRef=study.sourceEvidenceRef,
                    strategyVersion=study.strategyVersion,
                ),
            )
        )
        previous = name
    await db.flush()


async def main(path):
    study = Study.model_validate_json(Path(path).read_bytes())
    async with async_session_factory.begin() as db:
        await register(db, study)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
