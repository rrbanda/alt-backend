from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.brokers.alpaca_paper import amount, configured, fail, instrument, read, stamp
from app.config import settings

ET = ZoneInfo("America/New_York")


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


async def bars(identifier, start, end, cursor):
    _, symbol = await instrument(identifier)
    end = end or datetime.now(ET).date()
    start = start or end - timedelta(days=settings.ALPACA_BAR_LOOKBACK_DAYS)
    if end < start:
        fail("INVALID_DATE_RANGE", 400)
    params = dict(
        start=datetime.combine(start, time.min, ET).isoformat(),
        end=datetime.combine(end, time.max, ET).isoformat(),
        timeframe="1Day",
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
                session=stamp(b.get("t")).astimezone(ET).date(),
                openUsd=amount(b.get("o")),
                highUsd=amount(b.get("h")),
                lowUsd=amount(b.get("l")),
                closeUsd=amount(b.get("c")),
                volume=amount(b.get("v")),
                adjustment="RAW",
            )
        )
    return dict(items=items, nextCursor=data.get("next_page_token"))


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
