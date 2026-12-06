import re
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.brokers.alpaca_paper import amount, configured, fail, instrument, read, stamp
from app.config import settings

ET = ZoneInfo("America/New_York")

_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9./]{0,8}$")
_VALID_BAR_TIMEFRAMES = {"1Min", "5Min", "15Min", "1H", "1Day"}
_VALID_MOVER_TYPES = {"gainers", "losers", "most_actives"}


async def calendar(*, single=False, cursor=None):
    configured()
    clock = await read("/clock")
    now = stamp(clock.get("timestamp"))
    today = now.astimezone(ET).date()
    if not isinstance(clock.get("is_open"), bool):
        fail()
    try:
        start = date.fromisoformat(cursor) if cursor else today
    except ValueError:
        fail("INVALID_CURSOR", 400)
    if single and not clock["is_open"]:
        start = stamp(clock.get("next_open")).astimezone(ET).date()
    end = start if single else start + timedelta(days=settings.ALPACA_CALENDAR_WINDOW_DAYS)
    sessions = await read(
        "/calendar", {"start": start.isoformat(), "end": end.isoformat()}, shape=list
    )
    items = []
    try:
        for session in sessions:
            day = date.fromisoformat(session["date"])
            opens = datetime.combine(day, time.fromisoformat(session["open"]), ET)
            closes = datetime.combine(day, time.fromisoformat(session["close"]), ET)
            if not start <= day <= end or opens >= closes:
                fail()
            items.append(
                dict(
                    regularSession=opens <= now < closes,
                    session=day,
                    opensAt=opens,
                    closesAt=closes,
                    observedAt=now,
                )
            )
    except (KeyError, ValueError, TypeError):
        fail()
    if single:
        if len(items) != 1 or items[0]["regularSession"] != clock["is_open"]:
            fail("ALPACA_CLOCK_CALENDAR_MISMATCH")
        return items[0]
    return dict(items=items, nextCursor=(end + timedelta(days=1)).isoformat() if items else None)


async def quote(identifier):
    asset_id, symbol = await instrument(identifier)
    feed = settings.ALPACA_DATA_FEED
    data = await read(f"/stocks/{symbol}/quotes/latest", {"feed": feed}, market=True)
    q = data.get("quote")
    if data.get("symbol") != symbol or not isinstance(q, dict):
        fail()
    at = stamp(q.get("t"))
    bid, ask = amount(q.get("bp")), amount(q.get("ap"))
    from decimal import Decimal

    valid = 0 < Decimal(bid) <= Decimal(ask)
    age = (datetime.now(UTC) - at).total_seconds()
    return dict(
        items=[
            dict(
                instrumentId=asset_id,
                bidUsd=bid if valid else None,
                askUsd=ask if valid else None,
                observedAt=at,
                source="ALPACA",
                entitlement=feed.upper(),
                coverage="PARTIAL"
                if not valid
                else "STALE"
                if not 0 <= age <= settings.DISPLAY_QUOTE_MAX_AGE_SECONDS
                else "COMPLETE",
            )
        ],
        nextCursor=None,
    )


async def bars(identifier, start, end, cursor, timeframe: str = "1Day"):
    _, symbol = await instrument(identifier)
    if timeframe not in _VALID_BAR_TIMEFRAMES:
        fail("INVALID_TIMEFRAME", 400)
    end = end or datetime.now(ET).date()
    start = start or end - timedelta(days=settings.ALPACA_BAR_LOOKBACK_DAYS)
    if end < start:
        fail("INVALID_DATE_RANGE", 400)
    params = dict(
        start=datetime.combine(start, time.min, ET).isoformat(),
        end=datetime.combine(end, time.max, ET).isoformat(),
        timeframe=timeframe,
        adjustment="raw",
        feed=settings.ALPACA_DATA_FEED,
        limit=settings.ALPACA_BAR_PAGE_SIZE,
    )
    if cursor:
        params["page_token"] = cursor
    data = await read(f"/stocks/{symbol}/bars", params, market=True)
    if data.get("symbol") != symbol or not isinstance(data.get("bars"), list):
        fail()
    items = []
    for b in data["bars"]:
        if not isinstance(b, dict):
            fail()
        items.append(
            dict(
                session=stamp(b.get("t")).astimezone(ET).date().isoformat(),
                openUsd=amount(b.get("o")),
                highUsd=amount(b.get("h")),
                lowUsd=amount(b.get("l")),
                closeUsd=amount(b.get("c")),
                volume=amount(b.get("v")),
                adjustment="RAW",
                timeframe=timeframe,
            )
        )
    return dict(items=items, nextCursor=data.get("next_page_token"))


async def snapshots(symbols: list[str]) -> dict:
    configured()
    if not symbols or len(symbols) > 50:
        fail("SNAPSHOT_SYMBOL_LIMIT", 400)
    for sym in symbols:
        if not _SYMBOL_RE.match(sym):
            fail("INVALID_SYMBOL", 400)
    feed = settings.ALPACA_DATA_FEED
    data = await read(
        "/stocks/snapshots",
        {"symbols": ",".join(symbols), "feed": feed},
        market=True,
    )
    if not isinstance(data, dict):
        fail()
    items = []
    for sym in symbols:
        snap = data.get(sym)
        if not isinstance(snap, dict):
            continue
        lt = snap.get("latestTrade") or {}
        lq = snap.get("latestQuote") or {}
        db = snap.get("dailyBar") or {}
        pb = snap.get("prevDailyBar") or {}
        try:
            last_price = float(lt.get("p") or 0)
            prev_close = float(pb.get("c") or 0)
            change_pct = round((last_price - prev_close) / prev_close * 100, 4) if prev_close else None
            items.append(dict(
                symbol=sym,
                lastPrice=amount(lt.get("p")) if lt.get("p") is not None else None,
                lastTradeAt=stamp(lt["t"]).isoformat() if lt.get("t") else None,
                bidPrice=amount(lq.get("bp")) if lq.get("bp") is not None else None,
                askPrice=amount(lq.get("ap")) if lq.get("ap") is not None else None,
                quoteAt=stamp(lq["t"]).isoformat() if lq.get("t") else None,
                dailyOpen=amount(db.get("o")) if db.get("o") is not None else None,
                dailyHigh=amount(db.get("h")) if db.get("h") is not None else None,
                dailyLow=amount(db.get("l")) if db.get("l") is not None else None,
                dailyClose=amount(db.get("c")) if db.get("c") is not None else None,
                dailyVolume=amount(db.get("v")) if db.get("v") is not None else None,
                prevClose=amount(pb.get("c")) if pb.get("c") is not None else None,
                changePct=change_pct,
            ))
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            continue
    return dict(
        items=items,
        count=len(items),
        feed=feed.upper(),
        as_of=datetime.now(UTC).isoformat(),
    )


async def market_movers(top_type: str = "gainers") -> dict:
    configured()
    if top_type not in _VALID_MOVER_TYPES:
        fail("INVALID_MOVER_TYPE", 400)
    if top_type == "most_actives":
        data = await read(
            "/screener/stocks/most-actives",
            {"by": "volume", "top": 20},
            market=True,
            version="v1beta1",
        )
        raw = data.get("most_actives") or []
        if not isinstance(raw, list):
            fail()
        items = []
        for m in raw:
            if not isinstance(m, dict):
                continue
            items.append(dict(
                symbol=m.get("symbol"),
                volume=amount(m["volume"]) if m.get("volume") is not None else None,
                tradeCount=m.get("trade_count"),
                changePct=float(m["percent_change"]) if m.get("percent_change") is not None else None,
                lastPrice=amount(m["price"]) if m.get("price") is not None else None,
            ))
        return dict(type="most_actives", items=items, as_of=datetime.now(UTC).isoformat())
    else:
        data = await read(
            "/screener/stocks/movers",
            {"by": "percent_change", "top": 20},
            market=True,
            version="v1beta1",
        )
        raw = data.get(top_type) or []
        if not isinstance(raw, list):
            fail()
        items = []
        for m in raw:
            if not isinstance(m, dict):
                continue
            items.append(dict(
                symbol=m.get("symbol"),
                changePct=float(m["percent_change"]) if m.get("percent_change") is not None else None,
                changeUsd=amount(m["change"]) if m.get("change") is not None else None,
                lastPrice=amount(m["price"]) if m.get("price") is not None else None,
            ))
        return dict(type=top_type, items=items, as_of=datetime.now(UTC).isoformat())


async def news(identifier, cursor):
    configured()
    params = {"limit": settings.ALPACA_NEWS_PAGE_SIZE}
    asset_id = None
    if identifier:
        asset_id, params["symbols"] = await instrument(identifier)
    if cursor:
        params["page_token"] = cursor
    data = await read("/news", params, market=True, version="v1beta1")
    if not isinstance(data.get("news"), list):
        fail()
    try:
        items = [
            dict(
                sourceId=str(n["id"]),
                instrumentId=asset_id,
                headline=n["headline"],
                availableAt=stamp(n.get("updated_at") or n["created_at"]),
                sourceUrl=n["url"],
            )
            for n in data["news"]
        ]
    except (TypeError, KeyError):
        fail()
    return dict(items=items, nextCursor=data.get("next_page_token"))
