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


@router.get("", operation_id="getRisk")
async def get_risk(
    accountId: str, user: User = Depends(require_auth), db: AsyncSession = Depends(get_db)
):
    from datetime import UTC, datetime
    from hashlib import sha256

    from app.brokers import alpaca_paper as alpaca
    from app.services.account_service import require_account
    from app.services.funding_evidence import account_blockers

    account = await require_account(db, accountId, user.scope)
    alpaca.assert_binding(account)
    balance = await alpaca.read("/account")
    alpaca.check_identity(balance, account.broker_account_ref)
    if balance.get("currency") != "USD":
        alpaca.fail("NON_USD_ACCOUNT")
    equity = alpaca.amount(balance.get("equity"))
    observed = datetime.now(UTC)
    return dict(
        snapshotId=sha256(f"{account.id}:{observed}:{equity}".encode()).hexdigest(),
        accountId=account.id,
        mode="PAPER",
        observedAt=observed,
        coverage="PARTIAL",
        decision="BLOCK",
        regime="UNKNOWN",
        reasons=account_blockers(balance),
        fundedEquityUsd=equity,
        settledCashUsd=None,
        reservedUsd=None,
        portfolioHeatFraction=None,
        sectorLimits=[],
    )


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
