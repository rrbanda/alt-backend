"""AR-001/006: replay every eligible minute from an original dated IEX universe."""

import argparse
import asyncio
import json
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from hashlib import sha256

from fastapi import HTTPException
from sqlalchemy import select, text

from app.config import settings
from app.database import async_session_factory
from app.research import day_breakout as orb
from app.services import news_review
from app.services.day_universe import DayUniverse
from app.services.strategy_comparison import GRACE, HORIZON, mark, tape


def grid(captured, op, cl, through):
    """One observation a second after each minute; assume two seconds processing."""
    at = op + 16 * orb.MIN + timedelta(seconds=1)
    while at < cl - 15 * orb.MIN and at + timedelta(seconds=2) + HORIZON + GRACE <= min(
        cl, through
    ):
        if captured <= at:
            yield at
        at += orb.MIN


async def replay(day, through):
    if through.utcoffset() is None or through > datetime.now(UTC):
        raise ValueError("Completed data cutoff required")
    async with async_session_factory.begin() as db:
        await db.execute(text("SET TRANSACTION READ ONLY"))
        universe = await db.scalar(
            select(DayUniverse).where(
                DayUniverse.scope == settings.gate_scope,
                DayUniverse.version == orb.VERSION,
                DayUniverse.day == day,
            )
        )
        if not universe:
            raise ValueError("NO_POINT_IN_TIME_DAY_UNIVERSE")
    symbols = [r["symbol"] for r in universe.members]
    sessions = orb.windows(day)
    op, cl = sessions[-1]
    slots = list(grid(universe.captured, op, cl, through))
    if not slots or len(sessions) != 6:
        raise ValueError("NO_ELIGIBLE_REPLAY_WINDOW")
    first, last = (t.replace(second=0, microsecond=0) - orb.MIN for t in (slots[0], slots[-1]))
    needed = [(op, op + 14 * orb.MIN), (first - orb.MIN, last)]
    for prev, close in sessions[:-1]:
        if prev + (last - op) >= close:
            raise ValueError("COMPARABLE_SESSION_TOO_SHORT")
        needed.append((prev + (first - op), prev + (last - op)))
    data = {s: {} for s in symbols}
    unavailable = set()
    hashes = []
    for a, b in needed:
        while a <= b:
            end = min(b, a + 59 * orb.MIN)
            result, error = await orb.fetch_window(symbols, a, end)
            if error:
                unavailable.update(a + orb.MIN * i for i in range(int((end - a) / orb.MIN) + 1))
            hashes.append(
                sha256(
                    json.dumps(
                        [
                            a.isoformat(),
                            end.isoformat(),
                            error,
                            {
                                s: [(t.isoformat(), v) for t, v in (rows or {}).items()]
                                for s, rows in result.items()
                            },
                        ],
                        default=str,
                        sort_keys=True,
                    ).encode()
                ).hexdigest()
            )
            for s in symbols:
                data[s].update(result.get(s) or {})
            a = end + orb.MIN
    counts = Counter()
    cases = []
    cap_vol = Counter()
    for at in slots:
        minute = at.replace(second=0) - orb.MIN
        hist = [o + (minute - op) for o, _ in sessions[:-1]]
        for s in symbols:
            bars = data[s]
            req = [*(op + i * orb.MIN for i in range(15)), minute - orb.MIN, minute, *hist]
            if any(t in unavailable for t in req):
                counts["BAR_SOURCE_UNAVAILABLE"] += 1
                continue
            if any(t not in bars for t in req):
                counts["REQUIRED_MINUTE_MISSING"] += 1
                continue
            vols = [bars[t].get("v") for t in hist]
            row = orb.evaluate(s, at, sessions, bars, vols, None)
            if row["reason"] == "QUOTE_MISSING":
                cap_vol["priceVolumeCrossings"] += 1
                try:
                    row = orb.evaluate(s, at, sessions, bars, vols, await orb.quote_at(s, at))
                except (HTTPException, ValueError, TypeError, KeyError):
                    row = orb.row(s, "UNAVAILABLE", "QUOTE_SOURCE_UNAVAILABLE")
            counts[row["reason"]] += 1
            if row["state"] != "CONFIRMED":
                continue
            decision = at + timedelta(seconds=2)
            expiry = row["expiresAt"]
            h = decision + HORIZON
            ev, news = await news_review.review(s, at)
            if decision >= expiry:
                outcome = dict(state="MISSED_DECISION_WINDOW")
            else:
                try:
                    entry = await tape(s, decision, expiry)
                    exit = await tape(s, h, h + GRACE)
                    outcome = mark(
                        decision, expiry, D(row["evidence"]["ask"]), entry, exit, h, h + GRACE
                    )
                except (HTTPException, ValueError, TypeError, KeyError):
                    outcome = dict(state="QUOTE_EVIDENCE_UNAVAILABLE")
            cases.append(
                dict(
                    symbol=s,
                    asOf=at.isoformat(),
                    modeledDecisionAt=decision.isoformat(),
                    expiresAt=expiry.isoformat(),
                    evidence=row["evidence"],
                    newsReview=news,
                    newsRefs=[r["ref"] for r in ev],
                    baseline=outcome,
                )
            )
    net = [
        D(r["baseline"]["netPnlUsd"]) for r in cases if r["baseline"]["state"] == "MODELED_CLOSED"
    ]
    return dict(
        kind="RETROSPECTIVE_DEVELOPMENT_REPLAY",
        universe=universe.id,
        universeCapturedAt=universe.captured.isoformat(),
        day=day.isoformat(),
        dataThrough=through.isoformat(),
        firstAsOf=slots[0].isoformat(),
        lastAsOf=slots[-1].isoformat(),
        minutes=len(slots),
        symbols=len(symbols),
        symbolMinutes=sum(counts.values()),
        scanReasons=dict(counts),
        priceVolumeCrossings=cap_vol["priceVolumeCrossings"],
        confirmed=len(cases),
        sourceHashes=hashes,
        cases=cases,
        modeledCloses=len(net),
        resolvedOnlyNetUsd=str(sum(net)) if net else None,
        newsEligible=sum(bool(r["newsRefs"]) for r in cases),
        hermesVerdicts="NOT_RECREATED",
        qualification="RESEARCH_ONLY",
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("day", type=date.fromisoformat)
    p.add_argument("through", type=datetime.fromisoformat)
    args = p.parse_args()
    print(json.dumps(asyncio.run(replay(args.day, args.through)), sort_keys=True, indent=2))
