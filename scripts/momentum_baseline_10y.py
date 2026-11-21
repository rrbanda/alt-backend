"""AR-001 fixed 2016–25 baseline: development coverage and signal funnel."""

import argparse
import asyncio
import json
from collections import Counter
from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

from app.brokers import alpaca_paper as market
from app.research import alt_mom as m
from app.services.momentum_archive import Archive
from scripts.capture_momentum_session import put

START = date(2016, 1, 1)
HOLDOUT = date(2024, 1, 1)
END = date(2025, 12, 31)
STAGES = (
    "MEMBERSHIP_UNKNOWN",
    "OUTSIDE_UNIVERSE",
    "BAR_COVERAGE_OR_VINTAGE_INVALID",
    "PRICE",
    "LIQUIDITY",
    "NO_BREAKOUT",
    "VOLUME",
    "TREND",
    "SMA_DIRECTION",
    "RELATIVE_STRENGTH",
    "OFF_HIGH",
    "EARNINGS_UNKNOWN",
    "EARNINGS_SOON",
    "SPY_REGIME",
)


def calendar():
    return sorted(d for d in m.schedule(date(2014, 12, 1), END) if d <= END)


def evaluate(raw, archive):
    dates = calendar()
    bars = {}
    for b in raw["bars"]:
        d = market.stamp(b["t"]).astimezone(m.ET).date()
        if d in bars or d >= HOLDOUT or Decimal(str(b["c"])) <= 0:
            raise ValueError("INVALID_DEVELOPMENT_SPY_BARS")
        bars[d] = Decimal(str(b["c"]))
    if raw["symbol"] != "SPY" or raw.get("next_page_token"):
        raise ValueError("SPY_PAGE_UNKNOWN")
    rows = []
    for i, d in enumerate(dates):
        if not START <= d < HOLDOUT:
            continue
        window = dates[i - 199 : i + 1]
        permitted = (
            bars[d] * 200 > sum(bars[t] for t in window)
            if len(window) == 200 and all(t in bars for t in window)
            else None
        )
        r = dict(
            day=str(d),
            regime=permitted,
            qualifyingSignals=0 if permitted is False else None,
            funnel=None,
            overlap=None,
            executionData="UNASSESSED",
            archive="MISSING",
        )
        f = archive / (str(d) + ".json")
        if f.exists():
            blob = f.read_bytes()
            a = Archive.model_validate_json(blob)
            if a.batch.session != d or a.evidenceClass != "PROVIDER_ARCHIVE":
                raise ValueError("INVALID_HISTORICAL_ARCHIVE")
            result = m.scan(a.batch)
            why = [set(x["reasons"]) for x in result["evaluated"]]
            r["archive"] = "COMPLETE" if a.universeComplete else "PARTIAL"
            r["archiveSha256"] = sha256(blob).hexdigest()
            r["overlap"] = dict(Counter(reason for reasons in why for reason in reasons))
            removed = set()
            r["funnel"] = {}
            for stage in STAGES:
                removed.add(stage)
                r["funnel"][stage] = sum(not reasons.intersection(removed) for reasons in why)
            benchmark = a.batch.spy[-200:]
            if permitted is None or permitted != (
                benchmark[-1].close * 200 > sum(x.close for x in benchmark)
            ):
                raise ValueError("BENCHMARK_VINTAGE_CONFLICT")
            unknown = {
                "MEMBERSHIP_UNKNOWN",
                "EARNINGS_UNKNOWN",
                "BAR_COVERAGE_OR_VINTAGE_INVALID",
                "BAR_QUALITY_INVALID",
            }
            if a.universeComplete and not any(unknown & reasons for reasons in why):
                r["qualifyingSignals"] = len(result["ranked"])
        rows.append(r)
    return dict(
        strategy=m.VERSION,
        configSha256=sha256(m.CONFIG).hexdigest(),
        development=["2016-01-01", "2023-12-31"],
        holdout=["2024-01-01", "2025-12-31"],
        holdoutSessions=sum(d >= HOLDOUT for d in dates),
        rows=rows,
    )


async def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("archive", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--input", type=Path, help="Replay the saved SIP response offline")
    args = p.parse_args()
    params = dict(
        start="2014-12-01T00:00:00Z",
        end="2023-12-31T23:59:59Z",
        timeframe="1Day",
        feed="sip",
        adjustment="split",
        asof="2023-12-29",
        limit=10000,
    )
    response = (
        json.loads(args.input.read_bytes())
        if args.input
        else await market.read("/stocks/SPY/bars", params, market=True)
    )

    def store(obj):
        data = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode()
        h = sha256(data).hexdigest()
        put(args.output / (h + ".json"), data)
        return h

    h = store(response)
    result = evaluate(response, args.archive)
    result.update(benchmarkRequest=params, benchmarkResponseSha256=h)
    rows = result["rows"]
    print(
        json.dumps(
            dict(
                receipt=store(result),
                benchmark=h,
                development=len(rows),
                permitted=sum(r["regime"] is True for r in rows),
                blocked=sum(r["regime"] is False for r in rows),
                unknownSignals=sum(r["qualifyingSignals"] is None for r in rows),
                missingArchives=sum(r["archive"] == "MISSING" for r in rows),
                holdoutSessions=result["holdoutSessions"],
            )
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
