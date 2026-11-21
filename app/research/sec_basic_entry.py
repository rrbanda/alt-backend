"""AR-001/006. Alpaca Basic candidate; same deterministic decision in both modes."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.research.sec_yoy import BASIC_VERSION
from app.services.strategy_execution_policy import ProtectedEntry, within_bounds

POLICY = dict(
    version=BASIC_VERSION,
    decisionOffsetMinutes=17,
    windowSeconds=60,
    openSource="sip",
    openHorizonSeconds=60,
    quoteSource="iex",
    quoteAgeSeconds=10,
    upperBound="PRIOR_CLOSE_PLUS_2PCT",
    stop="PRIOR_CLOSE_MINUS_2_ATR14",
    entryTif="DAY",
    stopTif="GTC",
    holdSessions=20,
)


def window(session):
    start, close = session
    due = start + timedelta(minutes=POLICY["decisionOffsetMinutes"])
    return due, min(due + timedelta(seconds=60), close)


def evaluate(session, now, primary, tape, row, entry: ProtectedEntry):
    start, _ = session
    due, deadline = window(session)
    if not due <= now < deadline:
        return "OUTSIDE_BASIC_WINDOW"
    if primary not in {"N", "Q"}:
        return "PRIMARY_OPEN_UNKNOWN"
    prices = set()
    for t in tape:
        if t.get("x") != primary or not {"O", "Q"}.intersection(t.get("c") or []):
            continue
        if {"T", "U", "Z"}.intersection(t["c"]):
            continue
        stamp = datetime.fromisoformat(t["t"])
        px = Decimal(str(t["p"]))
        if (
            start <= stamp < start + timedelta(minutes=1)
            and px.is_finite()
            and px > 0
            and t["s"] > 0
        ):
            prices.add(px)
    if len(prices) != 1:
        return "PRIMARY_OPEN_UNKNOWN"
    if not row:
        return "IEX_QUOTE_UNAVAILABLE"
    at = datetime.fromisoformat(row["t"])
    if (
        not due <= at <= now
        or now - at > timedelta(seconds=10)
        or row.get("bx") != "V"
        or row.get("ax") != "V"
        or row.get("c") != ["R"]
        or min(row["bs"], row["as"]) <= 0
    ):
        return "IEX_QUOTE_UNCONFIRMED"
    bid, ask = Decimal(str(row["bp"])), Decimal(str(row["ap"]))
    return (
        "PRICE_CHECK_PASSED"
        if within_bounds(entry, prices.pop(), bid, ask)
        else "PRICE_CHECK_BLOCKED"
    )


async def observe_detail(account, asset_id, symbol, primary, session, entry):
    """Forward observation; never send an order or request current consolidated data."""
    from uuid import UUID

    from app.brokers import alpaca_paper as paper

    await paper.verify_account(account)
    due, end = window(session)
    if not due <= datetime.now(UTC) < end:
        return "OUTSIDE_BASIC_WINDOW"
    a = await paper.read("/assets/" + str(UUID(asset_id)))
    if (
        a.get("id") != asset_id
        or a.get("symbol") != symbol
        or a.get("class") != "us_equity"
        or a.get("tradable") is not True
        or a.get("status") != "active"
        or a.get("exchange") != {"N": "NYSE", "Q": "NASDAQ"}.get(primary)
    ):
        return "ASSET_MISMATCH"
    start = session[0]
    # At T+17 the whole one-minute opening interval is already >15 minutes old.
    params = dict(
        start=start.isoformat(),
        end=(start + timedelta(minutes=1)).isoformat(),
        feed="sip",
        limit=10000,
        sort="asc",
    )
    trades = []
    seen = set()
    for _ in range(30):
        page = await paper.read(f"/stocks/{symbol}/trades", params, market=True)
        if page.get("symbol") != symbol or "next_page_token" not in page:
            return "OPEN_TAPE_UNCONFIRMED"
        trades.extend(page.get("trades") or [])
        token = page["next_page_token"]
        if token is None:
            break
        if not token or token in seen:
            return "OPEN_TAPE_UNCONFIRMED"
        seen.add(token)
        params = params | dict(page_token=token)
    else:
        return "OPEN_TAPE_UNCONFIRMED"
    # Replay and forward both inspect the first update, not the best quote
    # later in the minute. A late worker cannot claim an earlier fill.
    at = datetime.now(UTC)
    if not due <= at < end:
        return "OUTSIDE_BASIC_WINDOW"
    quote = await paper.read(
        f"/stocks/{symbol}/quotes",
        dict(feed="iex", sort="asc", limit=1, start=due.isoformat(), end=at.isoformat()),
        market=True,
    )
    if quote.get("symbol") != symbol:
        return "IEX_QUOTE_UNAVAILABLE"
    quotes = quote.get("quotes") or []
    now = datetime.now(UTC)
    row = quotes[0] if quotes else None
    status = evaluate(session, now, primary, trades, row, entry)
    if status not in {"PRICE_CHECK_PASSED", "PRICE_CHECK_BLOCKED"}:
        return status
    from app.research.decisions import digest

    hits = [
        t
        for t in trades
        if t.get("x") == primary
        and {"O", "Q"}.intersection(t.get("c") or [])
        and not {"T", "U", "Z"}.intersection(t["c"])
        and start <= paper.stamp(t["t"]) < start + timedelta(minutes=1)
        and Decimal(str(t["p"])) > 0
        and t["s"] > 0
    ]
    price = str(Decimal(str(hits[0]["p"])))
    at = paper.stamp(row["t"])
    ref = digest(
        [
            BASIC_VERSION,
            asset_id,
            symbol,
            start.isoformat(),
            sorted(str(t["i"]) for t in hits),
            price,
            at.isoformat(),
            str(row["bp"]),
            str(row["ap"]),
            "sip-delayed",
            "iex",
        ]
    )
    return dict(
        state=status,
        assetId=asset_id,
        symbol=symbol,
        openingPrice=price,
        bid=str(row["bp"]),
        ask=str(row["ap"]),
        quoteAt=at.isoformat(),
        quoteRef=ref,
        observedAt=now.isoformat(),
        limit=str(entry.limit),
        stop=str(entry.stop),
    )


async def observe(*args, **kwargs):
    result = await observe_detail(*args, **kwargs)
    return result["state"] if isinstance(result, dict) else result
