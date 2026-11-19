from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.database import get_db
from app.schemas.accounts import AccountListOut, AccountOut, EnrollAccountIn, HoldingOut, TaxLotOut
from app.services import account_service

router = APIRouter(prefix="/accounts", tags=["accounts"])


@router.get("", response_model=AccountListOut)
async def list_accounts(
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> AccountListOut:
    accounts = await account_service.list_accounts(db, user.scope)
    return AccountListOut(accounts=[AccountOut(
        id=a.id, scope=a.scope, type=a.type, name=a.name,  # type: ignore[arg-type]
        broker_account_ref=a.broker_account_ref,
        sync_status=a.sync_status,  # type: ignore[arg-type]
        connected_at=a.connected_at,
        disconnected_at=a.disconnected_at,
    ) for a in accounts])


@router.post("", response_model=AccountOut, status_code=201)
async def enroll_account(
    body: EnrollAccountIn,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> AccountOut:
    a = await account_service.enroll_account(
        db, scope=user.scope, type=body.type, name=body.name,
        broker_account_ref=body.broker_account_ref,
    )
    return AccountOut(id=a.id, scope=a.scope, type=a.type, name=a.name,  # type: ignore[arg-type]
                      broker_account_ref=a.broker_account_ref,
                      sync_status=a.sync_status,  # type: ignore[arg-type]
                      connected_at=a.connected_at, disconnected_at=a.disconnected_at)


@router.post("/{account_id}/sync", response_model=AccountOut)
async def sync_account(
    account_id: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> AccountOut:
    await account_service.require_account(db, account_id, user.scope)
    raise HTTPException(503, {"error": "BROKER_READ_UNAVAILABLE"})


@router.post("/{account_id}/disconnect", response_model=AccountOut)
async def disconnect_account(
    account_id: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> AccountOut:
    a = await account_service.disconnect_account(db, account_id, user.scope)
    return AccountOut(id=a.id, scope=a.scope, type=a.type, name=a.name,  # type: ignore[arg-type]
                      broker_account_ref=a.broker_account_ref,
                      sync_status=a.sync_status,  # type: ignore[arg-type]
                      connected_at=a.connected_at, disconnected_at=a.disconnected_at)


@router.post("/{account_id}/evidence", status_code=202)
async def stage_evidence(
    account_id: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> dict:
    await account_service.require_account(db, account_id, user.scope)
    raise HTTPException(503, {"error": "EVIDENCE_STORAGE_UNAVAILABLE"})


@router.get("/{account_id}/lots", response_model=list[TaxLotOut])
async def list_tax_lots(
    account_id: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> list[TaxLotOut]:
    lots = await account_service.list_tax_lots(db, account_id, user.scope)
    return [TaxLotOut(id=l.id, holding_id=l.holding_id, lot_date=l.lot_date,
                      quantity=l.quantity, cost_basis_per_share=l.cost_basis_per_share)
            for l in lots]


@router.get("/{account_id}/history", response_model=list[HoldingOut])
async def list_equity_history(
    account_id: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> list[HoldingOut]:
    await account_service.require_account(db, account_id, user.scope)
    raise HTTPException(503, {"error": "EQUITY_HISTORY_UNAVAILABLE"})
