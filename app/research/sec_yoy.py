"""AR-001/006: quarterly GAAP EPS growth disclosed in original SEC 10-Q filings."""

import argparse
import json
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from pydantic import Field

from app.config import settings
from app.research.decisions import Frozen, Signed, digest

ID = "STRAT-002-SEC-EPS-YOY"
VERSION = ID + ".reference-v1"
BASIC_VERSION = ID + ".basic-iex-v1"
REGISTRY = dict(
    strategyId=ID,
    version=VERSION,
    name="Filed quarterly diluted EPS growth",
    status="RESEARCH_ONLY",
    evidenceId=None,
)
EVENT_POLICY = dict(
    id=VERSION,
    condition="QUARTERLY_DILUTED_EPS_GT_PRIOR_YEAR",
    start="FIRST_REGULAR_OPEN_AFTER_FILING_DAY",
    end="CLOSE_OF_20TH_REGULAR_SESSION",
    benchmark="SPY",
    measure="PAIRED_PRICE_RETURN",
    executionAuthority="NONE",
)
BASIC_REGISTRY = dict(REGISTRY, strategyId=BASIC_VERSION, version=BASIC_VERSION,
                      name="Filed quarterly diluted EPS growth · Alpaca Basic")
ET = ZoneInfo("America/New_York")


def check_research_window(terms):
    """Check before accessing dataset bytes, including recovery of queued work."""
    phase=terms.get("window")
    registered=terms.get("registration")
    if phase not in {"DEVELOPMENT","WALK_FORWARD"} or (
        registered is not None and registered.get("phase")!=phase
    ) or (phase=="WALK_FORWARD" and not registered):
        raise ValueError("SEC_HOLDOUT_REVIEW_REQUIRED")


class Fact(Frozen):
    start: date
    end: date
    val: Signed


class Filing(Frozen):
    cik: str = Field(pattern=r"^\d{10}$")
    symbol: str = Field(pattern=r"^[A-Z][A-Z0-9.-]{0,15}$")
    accession: str = Field(pattern=r"^\d{10}-\d{2}-\d{6}$")
    filed: date
    form: Literal["10-Q"]
    tag: Literal["us-gaap:EarningsPerShareDiluted"]
    unit: Literal["USD/shares"]
    quarter: Literal["Q1", "Q2", "Q3"]
    reportEnd: date
    facts: list[Fact] = Field(min_length=1, max_length=64)


class Export(Frozen):
    filings: list[Filing] = Field(max_length=4096)


def comparison(f: Filing):
    rows = {
        (v.start, v.end, Decimal(v.val)) for v in f.facts if 77 <= (v.end - v.start).days + 1 <= 105
    }
    current = [r for r in rows if r[1] == f.reportEnd]
    if len(current) != 1 or f.reportEnd >= f.filed:
        return None
    c = current[0]
    prior = [
        r
        for r in rows
        if 357 <= (c[1] - r[1]).days <= 373
        and 357 <= (c[0] - r[0]).days <= 373
        and abs((r[1] - r[0]).days - (c[1] - c[0]).days) <= 7
    ]
    if len(prior) != 1:
        return None
    return c[2], prior[0][2]


def scan_bytes(day, scope, mode, data, version=VERSION):
    if version not in {VERSION,BASIC_VERSION}:raise ValueError("Unknown SEC strategy version")
    try:
        if len(data) > 16 * 1024 * 1024:
            raise ValueError()
        archive = Export.model_validate_json(data)
        if len({f.cik for f in archive.filings}) != len(archive.filings):
            raise ValueError()
        available = datetime.combine(day + timedelta(days=1), time.min, ET)
        if available > datetime.now(UTC) or any(f.filed != day for f in archive.filings):
            raise ValueError()
    except (OSError, ValueError, OverflowError):
        raise HTTPException(422, {"error": "INVALID_SEC_YOY_EXPORT"}) from None
    snapshot = sha256(data).hexdigest()
    items = []
    evidence = {}
    missing = False
    for f in sorted(archive.filings, key=lambda x: x.cik):
        pair = comparison(f)
        if pair is None:
            missing = True
            continue
        actual, year_ago = pair
        if actual <= year_ago:
            continue
        instrument = "CIK:" + f.cik
        sid = digest([scope, mode, version, snapshot, instrument])
        url = f"https://www.sec.gov/Archives/edgar/data/{int(f.cik)}/{f.accession.replace('-', '')}/{f.accession}-index.htm"
        refs = [url, snapshot]
        evidence[sid] = dict(
            signalId=sid,
            snapshotId=snapshot,
            strategyVersion=version,
            observedAt=available.isoformat(),
            conditions=[
                dict(
                    name="same_quarter_diluted_eps_growth",
                    measuredValue=format(actual, "f"),
                    unit="USD/share",
                    comparator="GT",
                    threshold=format(year_ago, "f"),
                    result="PASS",
                    evidenceRefs=refs,
                )
            ],
            vetoes=["RESEARCH_ONLY", "ENTRY_POLICY_UNQUALIFIED"],
            citations=refs,
            commentary="Both quarterly actuals are from the same filing. Available after the filing day.",
        )
        items.append(
            dict(
                signalId=sid,
                instrumentId=instrument,
                symbol=f.symbol,
                previousStage=None,
                stage="MATCHED",
                eligibility="RESEARCH_ONLY",
                reasonCodes=["SEC_FILED_EPS", "ENTRY_POLICY_UNQUALIFIED"],
                orderStatus="UNKNOWN",
                ticketId=None,
                orderId=None,
                positionId=None,
            )
        )
    return (
        items,
        evidence,
        len(archive.filings),
        ["SEC_FILED_EPS", "PARTIAL_ISSUER_UNIVERSE", "RESEARCH_ONLY"]
        + (["NO_ORIGINAL_10Q_IN_SOURCE_BATCH"] if not archive.filings else [])
        + (["COMPARABLE_QUARTER_MISSING"] if missing else []),
    )


def extract(concept, symbol, accession, report_end):
    """Extract one accession from offline Company Concept JSON; ignore later restatements."""
    if concept["taxonomy"] != "us-gaap" or concept["tag"] != "EarningsPerShareDiluted":
        raise ValueError("Expected GAAP diluted EPS concept")
    facts = [r for r in concept["units"]["USD/shares"] if r["accn"] == accession]
    headers = {(r["filed"], r["form"], r["fp"]) for r in facts}
    if len(headers) != 1:
        raise ValueError("Missing or conflicting filing metadata")
    filed, form, quarter = headers.pop()
    return Filing(
        cik=str(concept["cik"]).zfill(10),
        symbol=symbol,
        accession=accession,
        filed=filed,
        form=form,
        tag="us-gaap:EarningsPerShareDiluted",
        unit="USD/shares",
        quarter=quarter,
        reportEnd=report_end,
        facts=[Fact(start=r["start"], end=r["end"], val=str(r["val"])) for r in facts],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Extract a single historical accession from an SEC Company Concept download"
    )
    for name in ["concept", "symbol", "accession", "report_end"]:
        parser.add_argument(name)
    args = parser.parse_args()
    concept = json.loads(Path(args.concept).read_bytes(), parse_float=Decimal)
    print(
        Export(
            filings=[extract(concept, args.symbol, args.accession, args.report_end)]
        ).model_dump_json(indent=2)
    )
