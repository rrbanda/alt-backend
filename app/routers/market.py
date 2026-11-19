from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from app.auth import User, require_auth
from app.schemas.market import ClockOut, RegimeOut
from app.services import market_service

router = APIRouter(prefix="/market", tags=["market"])


@router.get("/clock", response_model=dict)
async def get_market_clock(user: User = Depends(require_auth)) -> dict:
    return market_service.get_clock()


@router.get("/calendar", response_model=list)
async def list_sessions(user: User = Depends(require_auth)) -> list:
    return []


@router.get("/quotes", response_model=list)
async def get_quotes(
    instruments: str = Query(""),
    user: User = Depends(require_auth),
) -> list:
    ids = [i.strip() for i in instruments.split(",") if i.strip()]
    return market_service.get_quotes(ids)


@router.get("/instruments/{instrument_id}/bars", response_model=list)
async def list_bars(instrument_id: str, user: User = Depends(require_auth)) -> list:
    return []


@router.get("/regime", response_model=dict)
async def get_market_regime(user: User = Depends(require_auth)) -> dict:
    return market_service.get_regime()


@router.get("/corporate-actions", response_model=list)
async def list_corporate_actions(user: User = Depends(require_auth)) -> list:
    return []


@router.get("/news", response_model=list)
async def list_market_sources(user: User = Depends(require_auth)) -> list:
    return []
