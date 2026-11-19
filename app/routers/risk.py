from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.database import get_db
from app.models.risk import RiskSnapshot
from app.schemas.risk import RiskSnapshotOut, WhatIfResult

router = APIRouter(prefix="/risk", tags=["risk"])


def _observation(snap: RiskSnapshot) -> RiskSnapshotOut:
    return RiskSnapshotOut.model_validate(
        {
            "id": snap.id,
            "scope": snap.scope,
            "equity_usd": snap.equity_usd,
            "household_equity_usd": snap.household_equity_usd,
            "sector_caps": json.loads(snap.sector_caps),
            "existing_sector_usd": json.loads(snap.existing_sector_usd),
            "pending_reserves": json.loads(snap.pending_reserves),
            "risk_fraction": snap.risk_fraction,
            "as_of_utc": snap.as_of_utc,
        }
    )


def _snapshots(scope: str) -> Select[RiskSnapshot]:
    return (
        select(RiskSnapshot)
        .where(RiskSnapshot.scope == scope)
        .order_by(RiskSnapshot.as_of_utc.desc(), RiskSnapshot.id.desc())
    )


@router.get("", response_model=RiskSnapshotOut)
async def get_risk(
    user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
) -> RiskSnapshotOut:
    snap = await db.scalar(_snapshots(user.scope).limit(1))
    if snap is None:
        raise HTTPException(503, {"error": "NO_RISK_SNAPSHOT"})
    return _observation(snap)


@router.get("/history", response_model=list[RiskSnapshotOut])
async def list_risk_snapshots(
    user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
) -> list[RiskSnapshotOut]:
    return [_observation(snap) for snap in await db.scalars(_snapshots(user.scope))]


@router.get("/events", response_model=list)
async def list_risk_events(user: User = Depends(require_auth)) -> None:
    raise HTTPException(503, {"error": "RISK_EVENT_LEDGER_UNAVAILABLE"})


@router.post("/what-if", response_model=WhatIfResult)
async def evaluate_what_if(user: User = Depends(require_auth)) -> None:
    # No instrument-sector mapping or account-specific capacity in RiskSnapshot.
    raise HTTPException(503, {"error": "QUALIFIED_INSTRUMENT_AND_ACCOUNT_RISK_REQUIRED"})
