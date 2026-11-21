"""Daily-bar acquisition only, scoped to the locked Jan 7 2022 historical pilot."""

import asyncio
import json
import sys
from datetime import date, timedelta
from decimal import Decimal as D

from app.brokers import alpaca_paper as p
from app.research.alt_mom import schedule, ET


async def probe(symbols):
    day = date(2022, 1, 7)
    days = [d for d in schedule(day - timedelta(days=430), day) if d <= day][-252:]
    sem = asyncio.Semaphore(3)

    async def batch(names, start):
        async with sem:
            kw = dict(
                symbols=",".join(names),
                start=str(start) + "T00:00:00Z",
                end="2022-01-07T21:00:00Z",
                timeframe="1Day",
                feed="sip",
                adjustment="split",
                asof="2022-01-07",
                limit=10000,
            )
            pages = []
            for _ in range(12):
                res = await p.read("/stocks/bars", kw, market=True)
                pages.append(res)
                if not res.get("next_page_token"):
                    break
                kw["page_token"] = res["next_page_token"]
            else:
                raise ValueError("INCOMPLETE_BARS")
            return pages

    pieces = await asyncio.gather(
        *(batch(symbols[i : i + 90], days[-21]) for i in range(0, len(symbols), 90))
    )
    pages = [page for part in pieces for page in part]

    def series(pages):
        data = {}
        for page in pages:
            for s, bs in (page["bars"] or {}).items():
                dst = data.setdefault(s, {})
                for b in bs:
                    d = p.stamp(b["t"]).astimezone(ET).date()
                    if d in dst:
                        raise ValueError("DUPLICATE_BAR")
                    dst[d] = b
        return data

    data = series(pages)
    passed = []
    unknown = 0
    for s in symbols:
        bs = data.get(s, {})
        if not all(d in bs for d in days[-21:]):
            unknown += 1
            continue
        today = bs[day]
        prev = [bs[d] for d in days[-21:-1]]
        if (
            D(today["c"]) >= 20
            and sum(D(bs[d]["c"]) * bs[d]["v"] for d in days[-20:]) >= 400000000
            and D(today["c"]) >= max(D(b["h"]) for b in prev) * D("1.001")
            and today["v"] * 20 >= D("1.25") * sum(b["v"] for b in prev)
        ):
            passed.append(s)
    names = ["SPY", *passed]
    full = await asyncio.gather(
        *(batch(names[i : i + 30], days[0]) for i in range(0, len(names), 30))
    )
    return dict(
        version="JAN07_BAR_DIAGNOSTIC_V1",
        session=str(day),
        symbols=symbols,
        days=days,
        shortPages=pages,
        fullPages=[p for part in full for p in part],
        passedShort=passed,
        missingShort=unknown,
        decisionEvidence="RETROSPECTIVE",
        feed="sip",
        adjustment="split",
    )


if __name__ == "__main__":
    print(
        json.dumps(asyncio.run(probe(json.loads(sys.argv[1]))), default=str, separators=(",", ":"))
    )
