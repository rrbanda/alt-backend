from __future__ import annotations

from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, Query

from app.auth import User, require_auth
from app.services import alpaca_market as market
from app.services import market_service

router = APIRouter(prefix="/market", tags=["market"])


@router.get("/clock", operation_id="getMarketClock")
async def get_market_clock(user: User = Depends(require_auth)):
    return await market.calendar(single=True)


@router.get("/calendar", operation_id="listSessions")
async def list_sessions(user: User = Depends(require_auth), cursor: str | None = None):
    return await market.calendar(cursor=cursor)


@router.get("/quotes", operation_id="getQuotes")
async def get_quotes(
    instrument_id: str | None = Query(None, alias="instrumentId"),
    user: User = Depends(require_auth),
):
    return await market.quote(instrument_id)


@router.get("/instruments/{instrument_id}/bars", operation_id="listBars")
async def list_bars(
    instrument_id: str,
    user: User = Depends(require_auth),
    start: date | None = Query(None, alias="from"),
    through: date | None = None,
    cursor: str | None = None,
    timeframe: Literal["1Min", "5Min", "15Min", "1H", "1Day"] = "1Day",
):
    return await market.bars(instrument_id, start, through, cursor, timeframe)


@router.get("/movers", operation_id="getMarketMovers")
async def get_market_movers(
    type: Literal["gainers", "losers", "most_actives"] = "gainers",
    user: User = Depends(require_auth),
):
    return await market.market_movers(type)


@router.get("/regime", response_model=dict)
async def get_market_regime(user: User = Depends(require_auth)) -> None:
    raise market_service.unavailable("regime")


@router.get("/corporate-actions", response_model=list)
async def list_corporate_actions(user: User = Depends(require_auth)) -> None:
    raise market_service.unavailable("corporate action")


@router.get("/news", operation_id="listMarketSources")
async def list_market_sources(
    user: User = Depends(require_auth), instrumentId: str | None = None, cursor: str | None = None
):
    return await market.news(instrumentId, cursor)
