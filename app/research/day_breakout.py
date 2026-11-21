"""AR-001: read-only, long-only IEX opening-range pilot."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from functools import lru_cache
from hashlib import sha256
from zoneinfo import ZoneInfo

import pandas_market_calendars as calendars
from fastapi import HTTPException

from app.brokers import alpaca_paper as market
from app.services import day_universe

ID = "STRAT-003-ORB"
VERSION = day_universe.VERSION
MIN = timedelta(minutes=1)
REGISTRY = dict(
    strategyId=ID,
    version=VERSION,
    name="IEX opening-range breakout",
    status="RESEARCH_ONLY",
    evidenceId=None,
    profile=dict(
        holdingHorizon="DAY",
        overnight=False,
        maxHoldingSessions=1,
        scanCadence="ON_DEMAND_COMPLETED_MINUTE",
        universe=day_universe.METHOD,
        signalSource="IEX_MINUTE_BARS_AND_QUOTES",
        entryWindow="AFTER_FIRST_15_MINUTES",
        exitPolicy="SAME_REGULAR_SESSION_RESEARCH_ONLY",
    ),
)


@lru_cache(maxsize=32)
def windows(day):
    rows = calendars.get_calendar("NYSE").schedule(
        start_date=day - timedelta(days=20), end_date=day
    )
    if rows.empty or rows.index[-1].date() != day:
        return []
    return [
        (r.market_open.to_pydatetime(), r.market_close.to_pydatetime())
        for r in rows.iloc[-6:].itertuples()
    ]


def row(symbol, state, reason, evidence=None, expires=None):
    return dict(
        symbol=symbol, state=state, reason=reason, evidence=evidence or {}, expiresAt=expires
    )


def number(value):
    n = D(market.amount(value))
    if n <= 0:
        raise ValueError("NONPOSITIVE_MARKET_DATA")
    return n


def evaluate(symbol, at, sessions, bars, baseline, quote):
    op, close = sessions[-1]
    boundary = at.replace(second=0, microsecond=0)
    minute = boundary - MIN
    # Input is keyed by bar start. The partial bar at boundary is never consumed.
    invalid = "OPENING_BAR_INVALID"
    try:
        opening = [bars[op + i * MIN] for i in range(15)]
        if any(number(b["l"]) > number(b["h"]) for b in opening):
            raise ValueError("INVALID_OPENING_RANGE")
        high = max(number(b["h"]) for b in opening)
        low = min(number(b["l"]) for b in opening)
        invalid = "BREAKOUT_BAR_INVALID"
        last = number(bars[minute]["c"])
        volume = number(bars[minute]["v"])
        invalid = "PREVIOUS_BAR_INVALID"
        prior = number(bars[minute - MIN]["c"])
        invalid = "BASELINE_VOLUME_INVALID"
        if len(baseline) != 5:
            raise ValueError("BASELINE_INCOMPLETE")
        vols = [number(n) for n in baseline]
        evidence = dict(
            rangeHigh=str(high),
            rangeLow=str(low),
            priorClose=str(prior),
            barClose=str(last),
            barStart=minute.isoformat(),
            iexVolume=str(volume),
            baselineVolumes=[str(n) for n in vols],
            baselineMeanVolume=str(sum(vols) / 5),
            baselineSessions=[o.date().isoformat() for o, _ in sessions[:-1]],
        )
        if prior > high >= last:
            return row(symbol, "INVALIDATED", "CLOSE_BACK_INSIDE_RANGE", evidence)
        if not prior <= high < last:
            return row(symbol, "WATCHING", "NO_NEW_CROSS", evidence)
        if volume * 5 < sum(vols) * D("1.5"):
            return row(symbol, "WATCHING", "VOLUME_BELOW_THRESHOLD", evidence)
        if not quote:
            return row(symbol, "UNAVAILABLE", "QUOTE_MISSING", evidence)
        invalid = "QUOTE_FIELDS_INVALID"
        qt = market.stamp(quote["t"])
        bp, ap = number(quote["bp"]), number(quote["ap"])
        evidence.update(bid=str(bp), ask=str(ap), quoteAt=qt.isoformat())
        if not timedelta(0) <= at - qt < timedelta(seconds=10):
            return row(symbol, "UNAVAILABLE", "QUOTE_NOT_FRESH", evidence)
        if (
            quote.get("bx") != "V"
            or quote.get("ax") != "V"
            or quote.get("c") != ["R"]
            or min(number(quote["bs"]), number(quote["as"])) <= 0
            or ap < bp
        ):
            return row(symbol, "UNAVAILABLE", "QUOTE_NOT_REGULAR_TWO_SIDED_IEX", evidence)
        if bp <= high or (ap - bp) * 20000 > (ap + bp) * 20:
            return row(symbol, "WATCHING", "QUOTE_DOES_NOT_CONFIRM", evidence)
        return row(
            symbol,
            "CONFIRMED",
            "IEX_RANGE_AND_VOLUME_BREAKOUT",
            evidence,
            min(boundary + MIN, qt + timedelta(seconds=10), close - 15 * MIN),
        )
    except (KeyError, TypeError, ValueError, ArithmeticError, HTTPException):
        return row(symbol, "UNAVAILABLE", invalid)


async def bars_between(symbols, start, end):
    result = await market.read(
        "/stocks/bars",
        dict(
            symbols=",".join(symbols),
            timeframe="1Min",
            feed="iex",
            adjustment="raw",
            start=start.isoformat(),
            end=end.isoformat(),
            limit=10000,
        ),
        market=True,
    )
    if result.get("next_page_token"):
        raise ValueError("INCOMPLETE_BAR_PAGE")
    if not isinstance(result.get("bars"), dict):
        raise ValueError("INVALID_BAR_PAGE")
    mapped = {}
    for sym in symbols:
        data = {}
        try:
            for b in result["bars"].get(sym, []):
                stamp = market.stamp(b["t"])
                if stamp in data or not start <= stamp <= end or stamp.second or stamp.microsecond:
                    raise ValueError("INVALID_BAR_COVERAGE")
                data[stamp] = b
            mapped[sym] = data
        except (HTTPException, TypeError, KeyError, ValueError):
            mapped[sym] = None  # A malformed symbol must not invalidate the full response.
    return mapped


async def quote_at(symbol, at):
    reply = await market.read(
        f"/stocks/{symbol}/quotes",
        dict(
            feed="iex",
            sort="desc",
            limit=1,
            start=(at - timedelta(seconds=15)).isoformat(),
            end=at.isoformat(),
        ),
        market=True,
    )
    if reply.get("symbol") != symbol:
        raise ValueError("SYMBOL_MISMATCH")
    return next(iter(reply["quotes"] or []), None)


def source_reason(exc):
    if isinstance(exc, HTTPException) and isinstance(exc.detail, dict):
        code = exc.detail.get("error")
        if isinstance(code, str) and code.startswith("ALPACA_"):
            return code
    return "INVALID_PROVIDER_RESPONSE"


async def fetch_window(symbols, start, end):
    # A single retry is safe for a transient historical data GET. Never retry
    # denials, rate limits or successfully returned gaps as though they were outages.
    for attempt in range(2):
        try:
            return await bars_between(symbols, start, end), None
        except (HTTPException, ValueError, TypeError, KeyError) as e:
            code = source_reason(e)
            if attempt or code != "ALPACA_UNAVAILABLE":
                return {}, code


def input_data(symbol, windows):
    issues = []
    bars = {}
    volumes = []
    for stage, times, (mapping, error) in windows:
        if error or mapping.get(symbol) is None:
            issues.append(
                dict(
                    stage=stage,
                    cause=error or "INVALID_SYMBOL_BARS",
                    minutes=[t.isoformat() for t in times],
                )
            )
            continue
        series = mapping[symbol]
        missing = [t.isoformat() for t in times if t not in series]
        if missing:
            issues.append(dict(stage=stage, cause="BAR_NOT_RETURNED", minutes=missing))
        for t in times:
            if t not in series:
                continue
            if stage == "BASELINE":
                if "v" not in series[t]:
                    issues.append(
                        dict(stage=stage, cause="VOLUME_MISSING", minutes=[t.isoformat()])
                    )
                else:
                    volumes.append(series[t]["v"])
            else:
                bars[t] = series[t]
    return bars, volumes, issues


async def scan(db, scope, at=None):
    now = datetime.now(UTC)
    replay = at is not None
    if at is not None and (at.utcoffset() is None or at > now):
        raise HTTPException(422, {"error": "PAST_OFFSET_TIMESTAMP_REQUIRED"})
    at = (at or now).astimezone(UTC)
    day = at.astimezone(ZoneInfo("America/New_York")).date()
    sessions = windows(day)
    symbols, snapshot = await day_universe.resolve(
        db, scope, day, at, replay, sessions[-1] if sessions else None
    )
    if not replay:
        at = max(at, snapshot["capturedAt"])

    def finish(items):
        for item in items:
            item["instrumentId"] = snapshot.get("assetIds", {}).get(item["symbol"])
            if not replay and item["expiresAt"] and datetime.now(UTC) >= item["expiresAt"]:
                item.update(state="EXPIRED", reason="EXPIRED_DURING_COLLECTION")
            item["signalId"] = (
                sha256(
                    f"{VERSION}:{snapshot['id']}:{item['symbol']}:{item['evidence'].get('barStart')}".encode()
                ).hexdigest()
                if item["state"] == "CONFIRMED"
                else None
            )
        return dict(
            strategyVersion=VERSION,
            holdingHorizon="DAY",
            eligibility="RESEARCH_ONLY",
            feed="iex",
            observationKind="HISTORICAL_REPLAY" if replay else "ON_DEMAND",
            asOf=at,
            universe=symbols,
            universeSnapshot=snapshot,
            items=items,
        )

    if not symbols:
        return finish([])
    if not sessions or at < sessions[-1][0] or at >= sessions[-1][1] - 15 * MIN:
        return finish([row(s, "EXPIRED", "OUTSIDE_SIGNAL_WINDOW") for s in symbols])
    op = sessions[-1][0]
    if at < op + 16 * MIN:
        return finish(
            [row(s, "WATCHING", "WAIT_FOR_FIRST_COMPLETED_POST_RANGE_BAR") for s in symbols]
        )
    minute = at.replace(second=0, microsecond=0) - MIN
    offset = minute - op
    past = [o + offset for o, c in sessions[:-1] if o + offset + MIN <= c]
    if len(past) != 5:
        return finish(
            [row(s, "UNAVAILABLE", "FIVE_COMPARABLE_SESSIONS_UNAVAILABLE") for s in symbols]
        )
    opening, recent, *history = await asyncio.gather(
        fetch_window(symbols, op, op + 14 * MIN),
        fetch_window(symbols, minute - MIN, minute),
        *(fetch_window(symbols, t, t) for t in past),
    )
    inputs = [
        ("OPENING_RANGE", [op + i * MIN for i in range(15)], opening),
        ("PREVIOUS_MINUTE", [minute - MIN], recent),
        ("BREAKOUT_MINUTE", [minute], recent),
        *(("BASELINE", [t], h) for t, h in zip(past, history, strict=True)),
    ]

    slots = asyncio.Semaphore(4)

    async def one(s):
        bars, volumes, issues = input_data(s, inputs)
        if issues:
            first = issues[0]
            return row(
                s, "UNAVAILABLE", first["stage"] + "_" + first["cause"], dict(inputIssues=issues)
            )
        item = evaluate(s, at, sessions, bars, volumes, None)
        if item["reason"] != "QUOTE_MISSING":
            return item
        try:
            async with slots:
                q = await quote_at(s, at)
            return evaluate(s, at, sessions, bars, volumes, q)
        except (HTTPException, ValueError, TypeError, KeyError) as e:
            return row(s, "UNAVAILABLE", "QUOTE_" + source_reason(e), item["evidence"])

    return finish(await asyncio.gather(*(one(s) for s in symbols)))
