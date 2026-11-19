from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.database import get_db
from app.models.risk import RiskSnapshot
from app.schemas.risk import RiskSnapshotOut, WhatIfRequest, WhatIfResult
from app.services.risk_service import (
    check_sector_capacity, compute_notional, compute_planned_loss, size_position,
)

router = APIRouter(prefix="/risk", tags=["risk"])


@router.get("", response_model=RiskSnapshotOut | None)
async def get_risk(user: User = Depends(require_auth),
                    db: AsyncSession = Depends(get_db)) -> RiskSnapshotOut | None:
    import json
    from decimal import Decimal
    result = await db.execute(
        select(RiskSnapshot).where(RiskSnapshot.scope == user.scope)
        .order_by(RiskSnapshot.as_of_utc.desc()).limit(1)
    )
    snap = result.scalar_one_or_none()
    if not snap:
        return None
    return RiskSnapshotOut(
        id=snap.id, scope=snap.scope,
        equity_usd=snap.equity_usd, household_equity_usd=snap.household_equity_usd,
        sector_caps={k: Decimal(v) for k, v in json.loads(snap.sector_caps).items()},
        existing_sector_usd={k: Decimal(v) for k, v in json.loads(snap.existing_sector_usd).items()},
        pending_reserves={k: Decimal(v) for k, v in json.loads(snap.pending_reserves).items()},
        risk_fraction=snap.risk_fraction, as_of_utc=snap.as_of_utc,
    )


@router.get("/history", response_model=list[RiskSnapshotOut])
async def list_risk_snapshots(user: User = Depends(require_auth),
                               db: AsyncSession = Depends(get_db)) -> list[RiskSnapshotOut]:
    return []


@router.get("/events", response_model=list[dict])
async def list_risk_events(user: User = Depends(require_auth),
                            db: AsyncSession = Depends(get_db)) -> list[dict]:
    return []


@router.post("/what-if", response_model=WhatIfResult)
async def evaluate_what_if(
    body: WhatIfRequest,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> WhatIfResult:
    """
    T1/T2 oracle sizing without committing a reservation.
    Client-supplied equity and risk percentage are ignored — read from latest snapshot.
    """
    from decimal import Decimal
    import json
    result = await db.execute(
        select(RiskSnapshot).where(RiskSnapshot.scope == user.scope)
        .order_by(RiskSnapshot.as_of_utc.desc()).limit(1)
    )
    snap = result.scalar_one_or_none()
    if not snap:
        return WhatIfResult(
            instrument_id=body.instrument_id, proposed_shares=0,
            planned_loss=Decimal("0"), notional=Decimal("0"),
            binding_constraint="NO_RISK_SNAPSHOT", blocked=True,
            block_reason="No risk snapshot available.",
        )

    shares = size_position(
        equity_usd=Decimal(str(snap.equity_usd)),
        risk_fraction=Decimal(str(snap.risk_fraction)),
        bound_price=body.bound_price,
        stop_price=body.stop_price,
    )

    # Sector cap check
    existing = json.loads(snap.existing_sector_usd)
    pending = json.loads(snap.pending_reserves)
    sector = "GENERAL"
    cap_pct = Decimal("1.0")  # no cap by default
    for s, cap in json.loads(snap.sector_caps).items():
        cap_pct = Decimal(str(cap))
        sector = s
        break

    sector_shares = check_sector_capacity(
        household_equity_usd=Decimal(str(snap.household_equity_usd)),
        sector_cap_pct=cap_pct,
        existing_sector_usd=Decimal(str(existing.get(sector, "0"))),
        pending_reserves_usd=Decimal(str(pending.get(sector, "0"))),
        bound_price=body.bound_price,
    )
    final_shares = min(shares, sector_shares) if sector_shares > 0 else shares

    return WhatIfResult(
        instrument_id=body.instrument_id,
        proposed_shares=final_shares,
        planned_loss=compute_planned_loss(final_shares, body.bound_price, body.stop_price),
        notional=compute_notional(final_shares, body.bound_price),
        binding_constraint="RISK_BUDGET" if final_shares == shares else "SECTOR_CAP",
        blocked=final_shares == 0,
        block_reason="Zero shares — budget or cap exhausted." if final_shares == 0 else None,
    )
