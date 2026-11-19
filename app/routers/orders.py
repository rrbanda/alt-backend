from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import User, require_auth
from app.database import get_db
from app.models.order import OrderProjection, OrderWalEvent
from app.schemas.orders import FillEventOut, OrderOut

router = APIRouter(tags=["orders"])


@router.get("/orders", response_model=list[OrderOut])
async def list_orders(user: User = Depends(require_auth),
                       db: AsyncSession = Depends(get_db)) -> list[OrderOut]:
    result = await db.execute(
        select(OrderProjection).order_by(OrderProjection.updated_at.desc())
    )
    projs = result.scalars().all()
    return [OrderOut(
        id=p.id, scope=user.scope, leg_id=p.leg_id, status=p.status,  # type: ignore[arg-type]
        confirmed_quantity=p.confirmed_quantity, broker_ref=p.broker_ref,
        protection_status=p.protection_status,
        reconciliation_status=p.reconciliation_status, updated_at=p.updated_at,
    ) for p in projs]


@router.get("/orders/{order_id}", response_model=OrderOut)
async def get_order(order_id: str, user: User = Depends(require_auth),
                     db: AsyncSession = Depends(get_db)) -> OrderOut:
    result = await db.execute(select(OrderProjection).where(OrderProjection.id == order_id))
    p = result.scalar_one_or_none()
    if not p:
        raise HTTPException(404, {"error": "ORDER_NOT_FOUND"})
    return OrderOut(
        id=p.id, scope=user.scope, leg_id=p.leg_id, status=p.status,  # type: ignore[arg-type]
        confirmed_quantity=p.confirmed_quantity, broker_ref=p.broker_ref,
        protection_status=p.protection_status,
        reconciliation_status=p.reconciliation_status, updated_at=p.updated_at,
    )


@router.get("/positions", response_model=list[dict])
async def list_positions(user: User = Depends(require_auth),
                          db: AsyncSession = Depends(get_db)) -> list[dict]:
    return []


@router.post("/positions/{position_id}/exit-reviews", response_model=dict, status_code=201)
async def prepare_exit_review(position_id: str, user: User = Depends(require_auth),
                               db: AsyncSession = Depends(get_db)) -> dict:
    return {"position_id": position_id, "status": "REVIEW_PREPARED"}
