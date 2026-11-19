from __future__ import annotations

from fastapi import APIRouter, Depends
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
    a = await account_service.request_sync(db, account_id)
    return AccountOut(id=a.id, scope=a.scope, type=a.type, name=a.name,  # type: ignore[arg-type]
                      broker_account_ref=a.broker_account_ref,
                      sync_status=a.sync_status,  # type: ignore[arg-type]
                      connected_at=a.connected_at, disconnected_at=a.disconnected_at)


@router.post("/{account_id}/disconnect", response_model=AccountOut)
async def disconnect_account(
    account_id: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> AccountOut:
    a = await account_service.disconnect_account(db, account_id)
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
    return {"status": "STAGED", "account_id": account_id}


@router.get("/{account_id}/lots", response_model=list[TaxLotOut])
async def list_tax_lots(
    account_id: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> list[TaxLotOut]:
    lots = await account_service.list_tax_lots(db, account_id)
    return [TaxLotOut(id=l.id, holding_id=l.holding_id, lot_date=l.lot_date,
                      quantity=l.quantity, cost_basis_per_share=l.cost_basis_per_share)
            for l in lots]


@router.get("/{account_id}/history", response_model=list[HoldingOut])
async def list_equity_history(
    account_id: str,
    user: User = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
) -> list[HoldingOut]:
    holdings = await account_service.list_equity_history(db, account_id)
    return [HoldingOut(id=h.id, account_id=h.account_id, instrument_id=h.instrument_id,
                       display_ticker=h.display_ticker, quantity=h.quantity,
                       cost_basis_per_share=h.cost_basis, classification=h.classification,
                       as_of_utc=h.as_of_utc) for h in holdings]
