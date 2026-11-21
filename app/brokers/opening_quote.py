"""AR-001/002: read-only SIP opening preflight for a reconciled Alpaca asset mapping."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from fastapi import HTTPException

from app.brokers import alpaca_paper as paper
from app.research.decisions import digest
from app.services.funded_issuer import Quote


async def sip_read(path, params):
    try:
        return await paper.read(path, params, market=True)
    except HTTPException as e:
        if isinstance(e.detail, dict) and e.detail.get("error") == "ALPACA_PERMISSION_DENIED":
            paper.fail("REALTIME_SIP_PERMISSION_REQUIRED")
        raise


async def read_opening(account, asset_id, symbol, primary, session):
    start, end = session
    await paper.verify_account(account)
    now = datetime.now(UTC)
    if primary not in {"N", "Q"} or not start <= now < min(end, start + timedelta(seconds=60)):
        paper.fail("OPENING_WINDOW_OR_PRIMARY_UNQUALIFIED")
    asset = await paper.read("/assets/" + str(UUID(asset_id)))
    if (
        asset.get("id") != asset_id
        or asset.get("symbol") != symbol
        or asset.get("tradable") is not True
        or asset.get("status") != "active"
        or asset.get("class") != "us_equity"
    ):
        paper.fail("OPENING_ASSET_BINDING_CHANGED")
    # Fetch trades and quote outside the funding transaction. Incomplete pages
    # aren't proof of the opening auction. Never substitute a bar or last close.
    label = {"N": "NYSE", "Q": "NASDAQ"}[primary]
    if asset.get("exchange") != label:
        paper.fail("PRIMARY_EXCHANGE_MISMATCH")
    tape = await sip_read(
        f"/stocks/{symbol}/trades",
        dict(start=start.isoformat(), end=now.isoformat(), feed="sip", sort="asc", limit=10000),
    )
    if (
        tape.get("symbol") != symbol
        or "next_page_token" not in tape
        or tape["next_page_token"] is not None
    ):
        paper.fail("OPENING_TRADE_COVERAGE_INCOMPLETE")
    hits = [
        r
        for r in tape.get("trades") or []
        if r.get("x") == primary
        and set(r.get("c") or []) & {"O", "Q"}
        and not set(r.get("c") or []) & {"Z", "T", "U"}
        and start <= paper.stamp(r["t"]) <= now
        and Decimal(paper.amount(r["s"])) > 0
    ]
    prices = {Decimal(paper.amount(r["p"])) for r in hits}
    if len(prices) != 1 or min(prices) <= 0:
        paper.fail("PRIMARY_OPEN_UNKNOWN")
    q = await sip_read(f"/stocks/{symbol}/quotes/latest", {"feed": "sip"})
    row = q.get("quote") or {}
    at = paper.stamp(row.get("t"))
    bid, ask = Decimal(paper.amount(row.get("bp"))), Decimal(paper.amount(row.get("ap")))
    if (
        q.get("symbol") != symbol
        or row.get("c") != ["R"]
        or not 0 < bid <= ask
        or min(Decimal(paper.amount(row.get(k))) for k in ("bs", "as")) <= 0
        or at < min(paper.stamp(r["t"]) for r in hits)
        or not 0 <= (datetime.now(UTC) - at).total_seconds() <= 10
    ):
        paper.fail("FRESH_REGULAR_OPENING_QUOTE_REQUIRED")
    ref = digest(
        [
            asset_id,
            symbol,
            start.isoformat(),
            sorted(str(r["i"]) for r in hits),
            str(min(prices)),
            at.isoformat(),
            str(bid),
            str(ask),
            "sip",
        ]
    )
    return Quote(asset_id, at, start, end, min(prices), bid, ask, ref)
