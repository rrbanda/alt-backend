from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.models.backtest import RegisteredWindow, ResearchTrial
from app.research import sec_yoy
from app.research.decisions import POLICY, Frozen, digest
from app.services.session_scan import ID, VERSION

Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class Request(Frozen):
    strategyVersion: str
    datasetDigest: Hash
    parameterDigest: Hash
    trialRegistryId: str = Field(min_length=1, max_length=256)
    window: Literal["DEVELOPMENT", "WALK_FORWARD", "LOCKED_HOLDOUT"]


def read_dataset(expected):
    if not settings.PEAD_RESEARCH_ARCHIVE:
        raise HTTPException(503, {"error": "RESEARCH_ARCHIVE_UNAVAILABLE"})
    try:
        with (Path(settings.PEAD_RESEARCH_ARCHIVE) / (expected + ".json")).open("rb") as f:
            raw = f.read(16 * 1024 * 1024 + 1)
    except OSError:
        raise HTTPException(404, {"error": "DATASET_NOT_FOUND"}) from None
    if len(raw) > 16 * 1024 * 1024 or sha256(raw).hexdigest() != expected:
        raise HTTPException(409, {"error": "DATASET_DIGEST_MISMATCH"})
    return raw


def view(t):
    return dict(
        runId=t.id,
        strategyVersion=t.terms["strategyVersion"],
        status=t.state,
        evidenceId=t.id if t.report else None,
    )


def scoped(user):
    return select(ResearchTrial).where(
        ResearchTrial.scope == user.scope, ResearchTrial.mode == settings.TRADING_MODE.value
    )


async def queue(db, user, strategy, request):
    versions = {ID: (VERSION, POLICY["PEAD"]), sec_yoy.ID: (sec_yoy.VERSION, sec_yoy.EVENT_POLICY)}
    if strategy not in versions or request.strategyVersion != versions[strategy][0]:
        raise HTTPException(404, {"error": "STRATEGY_VERSION_NOT_FOUND"})
    from app.research.sec_portfolio import POLICY as COSTED

    accepted = {digest(versions[strategy][1])}
    if strategy == sec_yoy.ID:
        accepted.add(digest(COSTED))
    if request.parameterDigest not in accepted:
        raise HTTPException(409, {"error": "REFERENCE_POLICY_DIGEST_MISMATCH"})
    if strategy == sec_yoy.ID and request.window == "LOCKED_HOLDOUT":
        # Neither a gross event study nor the development ledger has a qualified
        # total-return benchmark and independent data review. Preserve the holdout.
        raise HTTPException(409, {"error": "SEC_HOLDOUT_REVIEW_REQUIRED"})
    from app.research.register_study import lock_registry

    await lock_registry(db, user.scope, settings.TRADING_MODE.value)
    wq = select(RegisteredWindow).where(
        RegisteredWindow.scope == user.scope, RegisteredWindow.mode == settings.TRADING_MODE.value
    )
    window = await db.scalar(wq.where(RegisteredWindow.dataset == request.datasetDigest))
    named = await db.scalar(wq.where(RegisteredWindow.registry_id == request.trialRegistryId))
    if window or named:
        if (
            window is None
            or named is None
            or window.id != named.id
            or window.phase != request.window
            or window.terms["parameterDigest"] != request.parameterDigest
            or window.terms["strategyVersion"] != request.strategyVersion
        ):
            raise HTTPException(409, {"error": "REGISTERED_WINDOW_CONFLICT"})
        prev = window.terms["previous"]
        if prev and not await db.scalar(
            scoped(user).where(ResearchTrial.registry_id == prev, ResearchTrial.state == "COMPLETE")
        ):
            raise HTTPException(409, {"error": "PRIOR_WINDOW_INCOMPLETE"})
    elif request.window != "DEVELOPMENT" or await db.scalar(wq.limit(1)):
        raise HTTPException(409, {"error": "PREREGISTERED_WINDOW_REQUIRED"})
    await run_in_threadpool(read_dataset, request.datasetDigest)
    terms = request.model_dump()
    if window:
        terms["registration"] = window.terms
    await db.execute(
        insert(ResearchTrial)
        .values(
            id=str(uuid4()),
            scope=user.scope,
            mode=settings.TRADING_MODE.value,
            registry_id=request.trialRegistryId,
            terms=terms,
            state="QUEUED",
        )
        .on_conflict_do_nothing(constraint="uq_scoped_trial_registry")
    )
    row = await db.scalar(scoped(user).where(ResearchTrial.registry_id == request.trialRegistryId))
    if row.terms != terms:
        raise HTTPException(409, {"error": "REGISTERED_TRIAL_CONFLICT"})
    return view(row)
