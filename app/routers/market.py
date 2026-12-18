from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, Query

from app.auth import User, require_auth
from app.brokers import alpaca_paper as alpaca
from app.services import alpaca_market as market
from app.services import market_service

router = APIRouter(prefix="/market", tags=["market"])


@router.get("/clock", operation_id="getMarketClock", response_model=None)
async def get_market_clock(user: User = Depends(require_auth)) -> dict[str, Any]:
    return await market.calendar(single=True)


@router.get("/calendar", operation_id="listSessions", response_model=None)
async def list_sessions(
    user: User = Depends(require_auth), cursor: str | None = None
) -> dict[str, Any]:
    return await market.calendar(cursor=cursor)


@router.get("/quotes", operation_id="getQuotes", response_model=None)
async def get_quotes(
    instrument_id: str | None = Query(None, alias="instrumentId"),
    user: User = Depends(require_auth),
) -> dict[str, Any]:
    return await market.quote(instrument_id)


@router.get("/instruments", operation_id="searchInstruments", response_model=None)
async def search_instruments(
    q: str | None = None,
    tradable: bool = True,
    asset_class: Literal["us_equity", "crypto", "us_option"] = "us_equity",
    user: User = Depends(require_auth),
) -> dict[str, Any]:
    return await market.asset_search(q, tradable, asset_class)


@router.get(
    "/instruments/{instrument_id}/bars/latest", operation_id="getLatestBar", response_model=None
)
async def get_latest_bar(
    instrument_id: str,
    user: User = Depends(require_auth),
) -> dict[str, Any]:
    return await market.latest_bar(instrument_id)


@router.get("/instruments/{instrument_id}/bars", operation_id="listBars", response_model=None)
async def list_bars(
    instrument_id: str,
    user: User = Depends(require_auth),
    start: date | None = Query(None, alias="from"),
    through: date | None = None,
    cursor: str | None = None,
    timeframe: Literal["1Min", "5Min", "15Min", "1H", "1Day"] = "1Day",
) -> dict[str, Any]:
    return await market.bars(instrument_id, start, through, cursor, timeframe)


@router.get("/instruments/{instrument_id}", operation_id="getInstrument", response_model=None)
async def get_instrument(
    instrument_id: str,
    user: User = Depends(require_auth),
) -> dict[str, Any]:
    return await market.asset_details(instrument_id)


@router.get("/movers", operation_id="getMarketMovers", response_model=None)
async def get_market_movers(
    type: Literal["gainers", "losers", "most_actives"] = "gainers",
    user: User = Depends(require_auth),
) -> dict[str, Any]:
    return await market.market_movers(type)


@router.get("/regime", response_model=dict)
async def get_market_regime(user: User = Depends(require_auth)) -> None:
    raise market_service.unavailable("regime")


@router.get("/corporate-actions", operation_id="listCorporateActions", response_model=None)
async def list_corporate_actions(
    symbol: str | None = None,
    since: date | None = None,
    until: date | None = None,
    user: User = Depends(require_auth),
) -> dict[str, Any]:
    return await market.corporate_actions(symbol, None, since, until)


@router.get("/news", operation_id="listMarketSources", response_model=None)
async def list_market_sources(
    user: User = Depends(require_auth), instrumentId: str | None = None, cursor: str | None = None
) -> dict[str, Any]:
    return await market.news(instrumentId, cursor)


# ---------------------------------------------------------------------------
# Watchlists — CRUD + sync
# ---------------------------------------------------------------------------


@router.get("/watchlists", operation_id="listWatchlists", response_model=None)
async def list_watchlists(user: User = Depends(require_auth)) -> dict[str, Any]:
    return await alpaca.watchlists_list()


@router.post("/watchlists", status_code=201, operation_id="createWatchlist", response_model=None)
async def create_watchlist(
    name: Annotated[str, Body()],
    symbols: Annotated[list[str], Body()],
    user: User = Depends(require_auth),
) -> dict[str, Any]:
    return await alpaca.watchlist_create(name, symbols)


@router.post("/watchlists/sync", operation_id="syncWatchlist", response_model=None)
async def sync_watchlist(
    name: Annotated[str, Body()],
    symbols: Annotated[list[str], Body()],
    user: User = Depends(require_auth),
) -> dict[str, Any]:
    return await alpaca.watchlist_sync(name, symbols)


@router.get("/watchlists/{watchlist_id}", operation_id="getWatchlist", response_model=None)
async def get_watchlist(watchlist_id: str, user: User = Depends(require_auth)) -> dict[str, Any]:
    return await alpaca.watchlist_get(watchlist_id)


@router.put("/watchlists/{watchlist_id}", operation_id="updateWatchlist", response_model=None)
async def update_watchlist(
    watchlist_id: str,
    name: Annotated[str, Body()],
    symbols: Annotated[list[str], Body()],
    user: User = Depends(require_auth),
) -> dict[str, Any]:
    return await alpaca.watchlist_update(watchlist_id, name, symbols)


@router.delete("/watchlists/{watchlist_id}", status_code=204, operation_id="deleteWatchlist")
async def delete_watchlist(watchlist_id: str, user: User = Depends(require_auth)) -> None:
    await alpaca.watchlist_delete(watchlist_id)
