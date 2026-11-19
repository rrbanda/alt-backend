"""One-off read-only check of the filed-EPS signal with observed historical IEX prices."""

import asyncio
from datetime import date, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

from app.brokers import alpaca_paper as paper
from app.research.decisions import digest
from app.research.sec_study import Dataset, Prices, report
from app.research.sec_yoy import EVENT_POLICY, Export
from app.services.alpaca_market import bars


async def main(files):
    await paper.identity()
    filings = [
        f for path in files for f in Export.model_validate_json(Path(path).read_bytes()).filings
    ]
    first = min(f.filed for f in filings)
    end = max(f.filed for f in filings) + timedelta(days=40)
    sessions = await paper.read(
        "/calendar", {"start": first.isoformat(), "end": end.isoformat()}, shape=list
    )
    calendar = [date.fromisoformat(s["date"]) for s in sessions]
    tapes = {}
    for ticker in sorted({"SPY", *(f.symbol for f in filings)}):
        observations = await bars(ticker, first, end, None)
        if observations["nextCursor"] is not None:
            raise ValueError("Incomplete price page")
        tapes[ticker] = {r["session"]: r for r in observations["items"]}
    rows = []
    for filing in filings:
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
        sourceRef="SEC_EDGAR_10Q",
        marketSourceRef="ALPACA:IEX:RAW_DAILY",
        calendar=calendar,
        filings=filings,
        prices=rows,
    )
    raw = dataset.model_dump_json().encode()
    job = SimpleNamespace(
        id="authorized-read-check",
        registry_id="selected-issuer-integration-check",
        terms=dict(
            datasetDigest=sha256(raw).hexdigest(),
            parameterDigest=digest(EVENT_POLICY),
            window="DEVELOPMENT",
        ),
    )
    _, result = report(job, raw)
    print("Dataset digest:", job.terms["datasetDigest"])
    print("Filings:", [(f.symbol, f.accession) for f in filings])
    print(
        "Window:",
        result["windows"][0]["events"],
        "events;",
        result["windows"][0]["signals"],
        "matches",
    )
    print("Historical paired excess price return (fraction):", result["gates"][0]["value"])
    print(
        "Study status:",
        result["assignedStatus"],
        "simulated trades:",
        result["windows"][0]["trades"],
    )


if __name__ == "__main__":
    import sys

    asyncio.run(main(sys.argv[1:] or ["examples/data/sec-yoy/2025-05-02.json"]))
