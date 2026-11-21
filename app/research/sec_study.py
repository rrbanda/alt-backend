"""Forward event study, not an execution simulator or a broker receipt."""

from datetime import UTC, date, datetime
from decimal import Decimal as D
from decimal import localcontext

from pydantic import Field

from app.research.decisions import Amount, Frozen
from app.research.sec_yoy import VERSION, Filing, comparison


class Prices(Frozen):
    cik: str
    session: date
    open: Amount
    close: Amount
    benchmarkOpen: Amount
    benchmarkClose: Amount


class Dataset(Frozen):
    sourceRef: str = Field(min_length=1, max_length=256)
    marketSourceRef: str = Field(min_length=1, max_length=256)
    calendar: list[date] = Field(min_length=1, max_length=20000)
    filings: list[Filing] = Field(min_length=1, max_length=4096)
    prices: list[Prices] = Field(max_length=100000)


def report(job, raw):
    from app.research.sec_yoy import check_research_window
    check_research_window(job.terms)
    data = Dataset.model_validate_json(raw)
    days = data.calendar
    if days != sorted(set(days)) or any(day.weekday() > 4 for day in days):
        raise ValueError("Ordered exchange sessions required")
    book = {(p.cik, p.session): p for p in data.prices}
    if len(book) != len(data.prices) or len({(f.cik, f.reportEnd) for f in data.filings}) != len(
        data.filings
    ):
        raise ValueError("Duplicate price or filing")
    signals = 0
    observations = []
    missing = 0
    with localcontext() as ctx:
        ctx.prec = 64
        for filing in data.filings:
            pair = comparison(filing)
            if pair is None:
                missing += 1
                continue
            if pair[0] <= pair[1]:
                continue
            signals += 1
            period = [d for d in days if d > filing.filed][:20]
            if days[0] > filing.filed or len(period) != 20:
                missing += 1
                continue
            rows = [book.get((filing.cik, d)) for d in period]
            if any(
                r is None
                or min(D(r.open), D(r.close), D(r.benchmarkOpen), D(r.benchmarkClose)) <= 0
                for r in rows
            ):
                missing += 1
                continue
            excess = D(rows[-1].close) / D(rows[0].open) - D(rows[-1].benchmarkClose) / D(
                rows[0].benchmarkOpen
            )
            observations.append(excess)
    avg = (
        format((sum(observations) / len(observations)).quantize(D("1e-18")), "f")
        if observations and not missing
        else None
    )
    w = job.terms.get("registration")
    if w and (
        days[0] < date.fromisoformat(w["start"])
        or days[-1] > date.fromisoformat(w["end"])
        or any(
            not date.fromisoformat(w["start"]) <= f.filed <= date.fromisoformat(w["end"])
            for f in data.filings
        )
    ):
        raise ValueError("Study rows outside registered window")
    kind = {
        "DEVELOPMENT": "DEVELOPMENT",
        "WALK_FORWARD": "VALIDATION",
        "LOCKED_HOLDOUT": "HOLDOUT",
    }[job.terms["window"]]
    return None, dict(
        reportId=job.id,
        strategyVersion=VERSION,
        datasetDigest=job.terms["datasetDigest"],
        parameterDigest=job.terms["parameterDigest"],
        trialRegistryId=job.registry_id,
        generatedAt=datetime.now(UTC).isoformat(),
        lockedHoldout=kind == "HOLDOUT",
        gates=[
            dict(
                name="positive_mean_excess_price_return",
                population="COMPLETE_MATCHED_EVENTS",
                value=avg,
                unit="fraction",
                threshold="0",
                comparator="GT",
                status="MISSING" if avg is None else "PASS" if D(avg) > 0 else "FAIL",
            )
        ],
        costAssumptions=[
            "Forward price returns, no fees, dividends, cash allocation or simulated executions."
        ],
        warnings=["EVENT_STUDY_ONLY", "UNQUALIFIED_MARKET_COVERAGE", f"MISSING_EVENTS:{missing}"],
        benchmark="SPY_PRICE_RETURN",
        evidenceRefs=[job.terms["datasetDigest"]],
        dataSources=[data.sourceRef, data.marketSourceRef],
        sensitivity=[],
        assignedStatus="RESEARCH_ONLY" if avg is not None else "INSUFFICIENT_DATA",
        windows=[
            dict(
                kind=kind,
                start=days[0].isoformat(),
                end=days[-1].isoformat(),
                events=len(data.filings),
                signals=signals,
                trades=0,
                grossPnlUsd=None,
                netPnlUsd=None,
                netExpectancyR=None,
                confidenceInterval95R=None,
            )
        ],
    )
