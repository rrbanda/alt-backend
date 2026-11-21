"""AR-002/004 one-share mechanical estimate; never a swing record or actual fee."""

import asyncio
import re
from datetime import UTC, timedelta
from hashlib import sha256
from html import unescape
from time import monotonic
from uuid import UUID

import httpx

from app.brokers import alpaca_paper as p
from app.research.decisions import digest

VERSION = "AAPL_PUBLIC_SCHEDULE_ESTIMATE_20261117_V1"
PDF = "https://files.alpaca.markets/disclosures/library/BrokFeeSched.pdf"
PDF_HASH = "21891acdc9146b3475436691d094ee9cd6d452ca6153a1b6343f89bc8f94ee43"
GRID = "https://docs.alpaca.markets/us/docs/orders-at-alpaca"
ACCEPT = dict(
    version=VERSION,
    purpose="ONE_SHARE_AAPL_MECHANICAL_ONLY",
    accountFeePlan="UNVERIFIED",
    scheduleSha256=PDF_HASH,
    scheduleRevision="2026-11-17",
    stressSaleMultiple="2",
    commissionAssumption="ELITE_FIXED_PER_SHARE_STRESS_NOT_ACTUAL_ROUTE",
    precision="CENT_GRID_PRICES_AT_LEAST_ONE_USD_NOT_NATIVE_TICK",
    actualCosts="BROKER_POSTINGS_ONLY_UNRESOLVED_REMAINS_PENDING",
)
_sources = None


async def fetch(url):
    if url not in (PDF, GRID):
        raise ValueError("ALPACA_PUBLIC_SOURCE_REQUIRED")
    async with (
        asyncio.timeout(12),
        httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=10) as c,
    ):
        async with c.stream("GET", url) as res:
            res.raise_for_status()
            raw = bytearray()
            async for chunk in res.aiter_bytes():
                raw.extend(chunk)
                if len(raw) > 2_000_000:
                    raise ValueError("PUBLIC_SOURCE_TOO_LARGE")
            return bytes(raw)


async def sources(now):
    global _sources
    if (
        _sources
        and _sources[0] <= now < _sources[0] + timedelta(hours=1)
        and _sources[0].date() == now.date()
    ):
        return _sources
    _sources = None
    pdf, page = await asyncio.gather(fetch(PDF), fetch(GRID))
    if sha256(pdf).hexdigest() != PDF_HASH:
        raise ValueError("PUBLISHED_SCHEDULE_CHANGED")
    text = " ".join(unescape(re.sub("<[^>]+>", " ", page.decode())).split())
    if any(
        not re.search(label + r" price\s*>=\s*\$1\.00:\s*Max Decimals\s*=\s*2\b", text, re.I)
        for label in ("Limit", "Stop")
    ):
        raise ValueError("ALPACA_CENT_PRECISION_UNVERIFIED")
    _sources = (now, sha256(page).hexdigest())
    return _sources


def rates():
    # Pp. 2–4. Stress the published fixed equity routing charge; make no assertion
    # about partner fees, rebates, routing or actual commission for this account.
    return [
        dict(code=k, side=side, basis=basis, rate=v, minimumUsd="0", capUsd=None, roundUpUsd="0.01")
        for k, side, basis, v in [
            ("SEC", "SELL", "PRINCIPAL", "0.0000206"),
            ("TAF", "SELL", "SHARES", "0"),
            ("CAT", "BOTH", "SHARES", "0.000003"),
            ("COMMISSION", "BOTH", "SHARES", "0.0040"),
        ]
    ]


def posted_daily(activities, execution_ids):
    """Observed cash debits, already broker-aggregated/rounded. Never price fills here."""
    from decimal import Decimal as D

    from app.research.alt_mom import ET

    rows = {}
    for r in activities:
        if r["id"] in rows and rows[r["id"]] != r:
            raise ValueError("CONFLICTING_ACTIVITY_REVISION")
        rows[r["id"]] = r

    def day(r):
        return p.stamp(r["transaction_time"]).astimezone(ET).date().isoformat()

    if not execution_ids or not set(execution_ids) <= rows.keys():
        raise ValueError("PROBE_FILLS_NOT_RECONCILED")
    days = {day(rows[k]) for k in execution_ids}
    shared = {
        day(r) for k, r in rows.items() if r["activity_type"] == "FILL" and k not in execution_ids
    }
    if shared & days:
        return dict(postedFeesToDateUsd=None, dailyPosted={}, basis="UNATTRIBUTED_ACCOUNT_DAY")
    totals = {}
    refs = {}
    for k, r in rows.items():
        typ = r["activity_type"]
        if not typ.startswith("FEE") or r["date"] not in days:
            continue
        if r.get("status") != "executed" or r.get("currency") != "USD" or D(r["net_amount"]) > 0:
            return dict(postedFeesToDateUsd=None, dailyPosted={}, basis="UNRESOLVED_FEE_POSTING")
        group = r.get("activity_sub_type") or typ.removeprefix("FEE_")
        if group not in {"REG", "SEC", "TAF", "CAT", "COMMISSION"} or r["date"] in shared:
            return dict(postedFeesToDateUsd=None, dailyPosted={}, basis="UNATTRIBUTED_ACCOUNT_DAY")
        bucket = r["date"] + ":" + group
        totals[bucket] = totals.get(bucket, D(0)) - D(r["net_amount"])
        refs[k] = digest(r)
    return dict(
        postedFeesToDateUsd=str(sum(totals.values(), D(0))),
        dailyPosted={k: str(v) for k, v in totals.items()},
        basis="BROKER_POSTED_TO_DATE",
        postingRefs=refs,
    )


async def resolve(native, asset, symbol, now, *, read=p.read):
    start = monotonic()
    if (
        symbol != "AAPL"
        or str(UUID(native)) != native
        or str(UUID(asset)) != asset
        or now.utcoffset() is None
    ):
        raise ValueError("MECHANICAL_SCOPE_REQUIRED")
    now = now.astimezone(UTC)
    src_at, grid_hash = await sources(now)
    account = await read("/account")
    p.check_identity(account, native)
    a = await read("/assets/" + asset)
    if (
        account["status"] != "ACTIVE"
        or any(
            account.get(k) is not False
            for k in ("account_blocked", "trading_blocked", "trade_suspended_by_user")
        )
        or (a["id"], a["symbol"], a["name"], a["class"], a["exchange"], a["status"], a["tradable"])
        != (asset, "AAPL", "Apple Inc. Common Stock", "us_equity", "NASDAQ", "active", True)
    ):
        raise ValueError("MECHANICAL_IDENTITY_OR_ELIGIBILITY_CHANGED")
    from decimal import Decimal as D

    inc = a.get("price_increment")
    if inc is not None and (D(str(inc)) <= 0 or D(".01") % D(str(inc))):
        raise ValueError("GRID_CONFLICT")
    until = min(
        now + timedelta(seconds=60),
        src_at + timedelta(hours=1),
        now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1),
    )
    if now + timedelta(seconds=monotonic() - start) >= until:
        raise ValueError("SOURCE_EXPIRED")
    return dict(
        purpose="AAPL_MECHANICAL_ONLY",
        native=native,
        asset=asset,
        symbol=symbol,
        eligible=True,
        tradable=True,
        nativeRef=digest([native, asset, symbol, a["name"], a["exchange"], a["status"]]),
        feeSource="ALPACA_PUBLIC_FEE_SCHEDULE",
        accountFeePlan="UNVERIFIED",
        feePolicy=VERSION,
        feeScope="STRESS_RESERVE_ESTIMATE",
        feeModel="STRESS_2X_SELL_V1",
        feeRates=rates(),
        feeRef="sha256:" + PDF_HASH,
        feeSourceUrl=PDF,
        sourceObservedAt=src_at.isoformat(),
        maxEntryNotionalUsd="5000",
        tickUsd="0.01",
        gridBasis="ALPACA_COMPATIBLE_ORDER_GRID",
        tickEvidenceSha256=grid_hash,
        gridSourceUrl=GRID,
        regulatoryTickUsd=None,
        nativeObservedAt=now.isoformat(),
        validUntil=until.isoformat(),
    )
