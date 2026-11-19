"""One-off read-only check of the filed-EPS signal with observed historical IEX prices."""

import asyncio
from datetime import date
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

from app.brokers import alpaca_paper as paper
from app.research.decisions import digest
from app.research.sec_study import Dataset, Prices, report
from app.research.sec_yoy import EVENT_POLICY, Export
from app.services.alpaca_market import bars


async def main():
    await paper.identity()
    file = Path("examples/data/sec-yoy/2025-05-02.json")
    filing = Export.model_validate_json(file.read_bytes()).filings[0]
    end = date(2025, 6, 6)
    sessions = await paper.read(
        "/calendar", {"start": filing.filed.isoformat(), "end": end.isoformat()}, shape=list
    )
    calendar = [date.fromisoformat(s["date"]) for s in sessions]
    tapes = {}
    for ticker in (filing.symbol, "SPY"):
        observations = await bars(ticker, filing.filed, end, None)
        if observations["nextCursor"] is not None:
            raise ValueError("Incomplete price page")
        tapes[ticker] = {r["session"]: r for r in observations["items"]}
    rows = []
    for day in calendar:
        a, b = tapes[filing.symbol].get(day), tapes["SPY"].get(day)
        if a and b:
            rows.append(
                Prices(
                    cik=filing.cik,
                    session=day,
                    open=a["openUsd"],
                    close=a["closeUsd"],
                    benchmarkOpen=b["openUsd"],
                    benchmarkClose=b["closeUsd"],
                )
            )
    dataset = Dataset(
        sourceRef=filing.accession,
        marketSourceRef="ALPACA:IEX:RAW_DAILY",
        calendar=calendar,
        filings=[filing],
        prices=rows,
    )
    raw = dataset.model_dump_json().encode()
    job = SimpleNamespace(
        id="authorized-read-check",
        registry_id="one-event",
        terms=dict(
            datasetDigest=sha256(raw).hexdigest(),
            parameterDigest=digest(EVENT_POLICY),
            window="DEVELOPMENT",
        ),
    )
    _, result = report(job, raw)
    print(
        "Filing:",
        filing.accession,
        "first observed session:",
        calendar[1],
        "20th session:",
        calendar[20],
    )
    print("Historical paired excess price return (fraction):", result["gates"][0]["value"])
    print(
        "Study status:",
        result["assignedStatus"],
        "simulated trades:",
        result["windows"][0]["trades"],
    )


if __name__ == "__main__":
    asyncio.run(main())
