from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from app.auth import User, require_auth
from app.services import market_service

router = APIRouter(prefix="/market", tags=["market"])


@router.get("/clock", response_model=dict)
async def get_market_clock(user: User = Depends(require_auth)) -> None:
    raise market_service.unavailable("exchange clock")


@router.get("/calendar", response_model=list)
async def list_sessions(user: User = Depends(require_auth)) -> None:
    raise market_service.unavailable("exchange calendar")


@router.get("/quotes", response_model=list)
async def get_quotes(
    instrument_id: str | None = Query(None, alias="instrumentId"),
    user: User = Depends(require_auth),
) -> None:
    raise market_service.unavailable("display quote")


@router.get("/instruments/{instrument_id}/bars", response_model=list)
async def list_bars(instrument_id: str, user: User = Depends(require_auth)) -> None:
    raise market_service.unavailable("bar")


@router.get("/regime", response_model=dict)
async def get_market_regime(user: User = Depends(require_auth)) -> None:
    raise market_service.unavailable("regime")


@router.get("/corporate-actions", response_model=list)
async def list_corporate_actions(user: User = Depends(require_auth)) -> None:
    raise market_service.unavailable("corporate action")


@router.get("/news", response_model=list)
async def list_market_sources(user: User = Depends(require_auth)) -> None:
    raise market_service.unavailable("news")
