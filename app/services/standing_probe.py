"""Generate the mechanical intent from prior-session evidence and current quote only."""

import json
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING
from decimal import Decimal as D
from uuid import UUID

from sqlalchemy import text

from app.brokers import alpaca_paper as p
from app.config import settings
from app.database import async_session_factory
from app.research import alt_mom as m
from app.research import entry_timing as timing
from app.research.decisions import digest
from app.services import standing_grant as grants
from app.services.validation_gate import PROFILE, LegacyHold
from app.services.validation_timed_exit import POLICY


def ioc_price(bid, tick):
    bid, tick = D(str(bid)), D(str(tick))
    if not bid.is_finite() or not tick.is_finite() or min(bid, tick) <= 0:
        raise ValueError("INVALID_IOC_PRICE")
    price = (bid * D(".9985") / tick).to_integral_value(rounding=ROUND_CEILING) * tick
    if price > bid:
        raise ValueError("NO_MARKETABLE_TICK_WITHIN_BOUND")
    return format(price, "f")


async def reference_inputs(at, read, *, day=None):
    day = day or at.astimezone(m.ET).date()
    cal = m.schedule(day - timedelta(days=430), day)
    days = sorted(d for d in cal if d < day)[-252:]
    if day not in cal or len(days) != 252:
        raise ValueError("SESSION_COVERAGE")
    asset = await read("/assets/AAPL")
    if (
        asset["symbol"] != "AAPL"
        or asset["class"] != "us_equity"
        or asset["status"] != "active"
        or asset["tradable"] is not True
    ):
        raise ValueError("ASSET_UNVERIFIED")
    # Today's split changes yesterday's dollar units; require complete, empty action
    # coverage at this boundary rather than guessing an adjustment.
    actions = await read(
        "/corporate-actions",
        dict(symbols="AAPL", start=str(day), end=str(day), limit=1000),
        market=True,
        version="v1",
    )
    if actions.get("next_page_token") or any(actions["corporate_actions"].values()):
        raise ValueError("ACTION_REVIEW_REQUIRED")
    raw = await read(
        "/stocks/AAPL/bars",
        dict(
            start=str(days[0]) + "T00:00:00Z",
            end=cal[days[-1]].isoformat(),
            adjustment="split",
            asof=str(day),
            feed="sip",
            timeframe="1Day",
            limit=1000,
        ),
        market=True,
    )
    if raw.get("next_page_token") or raw["symbol"] != "AAPL":
        raise ValueError("DAILY_HISTORY_UNKNOWN")
    bars = tuple(
        m.Bar(
            session=p.stamp(r["t"]).astimezone(m.ET).date(),
            knownAt=at,
            open=r["o"],
            high=r["h"],
            low=r["l"],
            close=r["c"],
            volume=r["v"],
        )
        for r in raw["bars"]
    )
    m.check_bars(bars, days, cal, at)
    return asset, bars, cal


async def order_at(at, allow_market, read=p.read, *, native=None, resolver=None, policy=None):
    day = at.astimezone(m.ET).date()
    policy = policy or {}
    opening = timing.start(at, policy)
    if not opening <= at < opening + timedelta(minutes=1):
        raise ValueError("OUTSIDE_OPENING")
    asset, bars, cal = await reference_inputs(at, read)
    q = await read("/stocks/AAPL/quotes/latest", dict(feed="iex"), market=True)
    v = q["quote"]
    clock = await read("/clock")
    now = p.stamp(clock["timestamp"])
    timing.check_open(policy, now, now, p.stamp(v["t"]))
    if (
        q["symbol"] != "AAPL"
        or v.get("c") != ["R"]
        or v.get("ax") != "V"
        or v.get("bx") != "V"
        or min(D(str(v[k])) for k in ("bs", "as")) < 1
        or not clock["is_open"]
        or not opening <= now < opening + timedelta(minutes=1)
        or not timedelta(0) <= now - p.stamp(v["t"]) <= timedelta(seconds=10)
        or abs(now - at) > timedelta(seconds=5)
    ):
        raise ValueError("QUOTE_OR_SESSION_UNCONFIRMED")
    if resolver is None:
        from app.services.aapl_public_reserve import resolve as resolver
    meta = await resolver(native, str(UUID(asset["id"])), "AAPL", now)
    tick = D(meta["tickUsd"])
    if p.stamp(meta["validUntil"]) <= now:
        raise ValueError("INSTRUMENT_TERMS_EXPIRED")
    lim, sl, tp = m.planned_prices(
        bars[-1].close, m.atr(bars), D(str(v["bp"])), D(str(v["ap"])), tick
    )
    return bracket_terms(
        day, opening, policy, asset, bars, cal, meta, tick, lim, sl, tp, allow_market
    )


def bracket_terms(day, opening, policy, asset, bars, cal, meta, tick, lim, sl, tp, allow_market):
    from app.services.instrument_underwriting import priced_terms

    meta = priced_terms(meta, lim, 1)
    fee = D(meta["feeUsd"])
    if not D(1) <= sl < lim <= 5000 or fee < 0 or lim - sl + fee > 125:
        raise ValueError("PROBE_BUDGET")
    due, cut = m.exit_window(day)
    return dict(
        **timing.fields(policy),
        kind="MECHANICAL",
        asset=str(UUID(asset["id"])),
        symbol="AAPL",
        qty=1,
        side="buy",
        limit=str(lim),
        stop=str(sl),
        target=str(tp),
        feeBound=str(fee),
        underwriting=meta,
        orderClass="bracket",
        tif="gtc",
        extendedHours=False,
        validFrom=opening.isoformat(),
        cancelAt=opening.replace(hour=10, minute=0).isoformat(),
        exitPolicy=POLICY,
        standingPricing="ATR14_2R",
        tick=str(tick),
        priceSource=digest([b.model_dump(mode="json") for b in bars]),
        timeExit={
            "from": due.isoformat(),
            "until": cut.isoformat(),
            "side": "sell",
            "qty": 1,
            "orderType": "limit",
            "timeInForce": "ioc",
            "minPrice": str(tick),
            "extendedHours": False,
            "residual": "ONE_ORIGINAL_PRICE_OCO",
            "protectDuringPause": True,
            "recoveryUntil": cal[day].isoformat(),
            "allowMarketFallback": allow_market,
        },
    )


async def compile_once():
    scope = settings.gate_scope
    n = settings.MOMENTUM_VALIDATION_ACCOUNT_ID
    now = datetime.now(UTC)
    if not timing.possible(now):
        return
    async with async_session_factory() as db:
        desk = await db.scalar(
            text("select desk from standing_sleeves where scope=:s and native=:n"),
            dict(s=scope, n=n),
        )
        if not desk or await db.scalar(
            text("select ticket from standing_probes where native=:n"), dict(n=n)
        ):
            return
        g = await grants.active(db, scope, desk, n, now)
    if not timing.due(now, g["policy"]) or g["policy"].get("procedureScope") == "swing":
        return
    order = await order_at(now, g["policy"]["allowMarketFallback"], native=n, policy=g["policy"])
    async with async_session_factory.begin() as db:
        await grants.pinned(db, scope, desk, n, lock=True)
        row = await grants.active(db, scope, desk, n, datetime.now(UTC), grant_id=g["id"])
        if await db.scalar(text("select ticket from standing_probes where native=:n"), dict(n=n)):
            return
        expires = p.stamp(order["validFrom"]) + timedelta(minutes=1)
        if row["expires"] is not None:
            expires = min(expires, row["expires"])
        if datetime.now(UTC) >= expires:
            raise ValueError("ENTRY_WINDOW_EXPIRED")
        body = dict(
            activation=row["id"],
            generation=0,
            profile=PROFILE,
            authorizationMode=grants.MODE,
            desk=desk,
            native=n,
            scope=scope,
            order=order,
            expires=expires.isoformat(),
        )
        kw = dict(s=scope, d=desk, n=n, g=row["id"], e=expires, i=digest(body), t=json.dumps(body))
        await db.execute(
            text("""insert into paper_validation_gates
           select scope,desk,native,0,:e,:g,baseline,'PAPER_TEST_READY'
           from standing_sleeves where scope=:s and desk=:d and native=:n"""),
            kw,
        )
        await db.execute(
            text("""insert into paper_validation_tickets
            (id,scope,desk,activation,generation,terms,expires)
           values(:i,:s,:d,:g,0,cast(:t as jsonb),:e)"""),
            kw,
        )
        await db.execute(text("insert into standing_probes values(:n,:g,:i)"), kw)


async def check(db, desk, native, ident, *, lock=False, entry=True):
    await grants.pinned(db, settings.gate_scope, desk, native, lock=lock)
    key = await db.scalar(
        text("select grant_id from standing_probes where native=:n and ticket=:i"),
        dict(n=native, i=ident),
    )
    if not key:
        raise ValueError("ATTRIBUTED_PROBE_REQUIRED")
    g = await grants.active(
        db, settings.gate_scope, desk, native, datetime.now(UTC), for_entry=entry, grant_id=key
    )
    if entry:
        order = await db.scalar(
            text("select terms->'order' from paper_validation_tickets where id=:i"), dict(i=ident)
        )
        now = datetime.now(UTC)
        if timing.fields(order) != timing.fields(g["policy"]):
            raise ValueError("PROBE_TIMING_CHANGED")
        if timing.fields(order) and (
            g["policy"].get("procedureScope") != "mechanical"
            or order.get("entryTiming") != timing.OPEN
            or p.stamp(order["validFrom"]) != timing.start(now, g["policy"])
            or not timing.due(now, g["policy"])
        ):
            raise ValueError("OPEN_PROBE_GRANT_MISMATCH")
    return LegacyHold(1, 0, key, "STANDING_PAPER_PROBE")


async def cancel_parent(engine, t, send, oid):
    import asyncio

    from sqlalchemy.ext.asyncio import AsyncSession

    async with engine.connect() as cx:
        try:
            from app.services.mechanical_fence import fence

            await fence(
                cx, settings.gate_scope, t["native"], t["terms"]["order"]["asset"], session=True
            )
            async with AsyncSession(bind=cx) as db:
                await check(db, t["desk"], t["native"], t["id"], entry=False)
                await db.commit()
            async with asyncio.timeout(3):
                await send("DELETE", "/" + str(UUID(oid)))
        finally:
            await cx.invalidate()
