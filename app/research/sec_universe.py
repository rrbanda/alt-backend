"""
Broad-universe SEC EDGAR 10-Q filing fetcher for STRAT-002-SEC-EPS-YOY.

Fetches quarterly diluted EPS facts for every company in the SEC EDGAR
XBRL company facts database. Excludes the four pilot accessions so the
prior ad-hoc study does not contaminate the registered windows.

No I/O at import time. All network calls are async and read-only.
No broker credentials required or accepted.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx

from app.research.sec_yoy import Export, Filing, Fact

log = logging.getLogger(__name__)

# Hardcoded pilot accessions to exclude from every study window (not data contamination).
# The four issuers were observed in the pilot probe and must not reappear.
EXCLUDED_ACCESSIONS: frozenset[str] = frozenset(
    [
        "0000320193-25-000057",  # AAPL Q2 2025
        "0000789019-25-000012",  # MSFT Q3 FY2025
        "0001652044-25-000038",  # GOOGL Q1 2025
        "0001018724-25-000025",  # AMZN Q1 2025
    ]
)

_EDGAR_BASE = "https://data.sec.gov"
_TICKERS_URL = f"{_EDGAR_BASE}/files/company_tickers.json"
_FACTS_URL = f"{_EDGAR_BASE}/api/xbrl/companyfacts/CIK{{cik}}.json"

# EPS XBRL tag and unit we select
_EPS_TAG = "us-gaap:EarningsPerShareDiluted"
_EPS_UNIT = "USD/shares"

# EDGAR API polite rate limit: 8 req/s to stay under the documented 10/s limit
_RATE_LIMIT_DELAY = 0.13


async def _get(client: httpx.AsyncClient, url: str, **kw: Any) -> Any:
    r = await client.get(url, **kw)
    r.raise_for_status()
    return r.json()


async def fetch_company_tickers(client: httpx.AsyncClient) -> dict[str, dict[str, str]]:
    """Returns {cik_padded: {ticker, title}} for all EDGAR companies."""
    raw = await _get(client, _TICKERS_URL)
    return {
        str(v["cik_str"]).zfill(10): {"ticker": v["ticker"], "title": v["title"]}
        for v in raw.values()
    }


async def fetch_eps_filings(
    client: httpx.AsyncClient,
    cik: str,
    ticker: str,
    start: date,
    end: date,
) -> list[Filing]:
    """
    Returns Filing objects for 10-Q filings whose `filed` date falls in [start, end].
    Returns [] if the company has no XBRL EPS data or no matching filings.
    """
    try:
        data = await _get(client, _FACTS_URL.format(cik=cik))
    except (httpx.HTTPStatusError, httpx.RequestError) as exc:
        log.debug("EDGAR facts unavailable for CIK %s: %s", cik, exc)
        return []

    units = (
        data.get("facts", {})
        .get("us-gaap", {})
        .get("EarningsPerShareDiluted", {})
        .get("units", {})
        .get("USD/shares", [])
    )
    if not units:
        return []

    # Group annual facts by accession so we can pair quarters
    by_accession: dict[str, list[dict[str, Any]]] = {}
    for entry in units:
        if entry.get("form") == "10-Q" and entry.get("filed"):
            by_accession.setdefault(entry["accession"], []).append(entry)

    filings: list[Filing] = []
    for accession, facts in by_accession.items():
        if accession in EXCLUDED_ACCESSIONS:
            continue
        filed_str = facts[0].get("filed", "")
        try:
            filed = date.fromisoformat(filed_str)
        except ValueError:
            continue
        if not (start <= filed <= end):
            continue

        # Identify the report quarter: the shortest-period fact is the quarter
        quarters = sorted(facts, key=lambda f: (date.fromisoformat(f["end"]) - date.fromisoformat(f["start"])).days)
        annual = [f for f in facts if (date.fromisoformat(f["end"]) - date.fromisoformat(f["start"])).days > 200]
        qtrs = [f for f in facts if (date.fromisoformat(f["end"]) - date.fromisoformat(f["start"])).days <= 100]

        if not qtrs:
            continue

        # Pick the most recent period-end quarter fact as the report period
        qtr = max(qtrs, key=lambda f: f["end"])
        report_end = date.fromisoformat(qtr["end"])
        q_month = report_end.month
        quarter: str
        if q_month <= 3:
            quarter = "Q1"
        elif q_month <= 6:
            quarter = "Q2"
        else:
            quarter = "Q3"

        # Build the facts list: include the quarter and YOY comparisons
        fact_rows: list[Fact] = []
        for f in facts:
            try:
                fact_rows.append(Fact(start=f["start"], end=f["end"], val=str(f["val"])))
            except (KeyError, ValueError):
                continue

        if len(fact_rows) < 2:
            continue

        try:
            filing = Filing(
                cik=cik,
                symbol=ticker.upper()[:16],
                accession=accession,
                filed=filed,
                form="10-Q",
                tag=_EPS_TAG,
                unit=_EPS_UNIT,
                quarter=quarter,  # type: ignore[arg-type]
                reportEnd=report_end,
                facts=fact_rows[:64],
            )
            filings.append(filing)
        except Exception as exc:
            log.debug("Invalid filing for %s %s: %s", ticker, accession, exc)
            continue

    return filings


async def fetch_universe_filings(
    cik_tickers: dict[str, str],
    start: date,
    end: date,
    *,
    max_concurrency: int = 5,
) -> list[Filing]:
    """
    Fetches 10-Q EPS filings for every CIK in cik_tickers within [start, end].
    cik_tickers: {padded_cik: ticker}
    Returns combined list of Filing objects, pilot accessions excluded.
    """
    sem = asyncio.Semaphore(max_concurrency)
    results: list[Filing] = []

    async def _fetch_one(client: httpx.AsyncClient, cik: str, ticker: str) -> None:
        async with sem:
            await asyncio.sleep(_RATE_LIMIT_DELAY)
            filings = await fetch_eps_filings(client, cik, ticker, start, end)
            results.extend(filings)
            if filings:
                log.info("  %s (%s): %d filings", ticker, cik, len(filings))

    headers = {"User-Agent": "alt-backend research/0.1 (operator contact: operator@localhost)"}
    async with httpx.AsyncClient(headers=headers, timeout=30.0) as client:
        tasks = [
            _fetch_one(client, cik, ticker)
            for cik, ticker in cik_tickers.items()
        ]
        await asyncio.gather(*tasks)

    # Sort by filed date for reproducibility
    results.sort(key=lambda f: (f.filed, f.cik, f.accession))
    log.info("Total filings fetched: %d (excluding %d pilot accessions)", len(results), len(EXCLUDED_ACCESSIONS))
    return results


def load_sp500_ciks(path: Path | None = None) -> dict[str, str]:
    """
    Returns {padded_cik: ticker} for S&P 500 constituents.
    If path is provided, reads a JSON file of the form {"CIK": "TICKER", ...}.
    Otherwise returns a curated list of ~50 large-cap names for offline testing.
    """
    if path and path.exists():
        raw = json.loads(path.read_bytes())
        return {str(k).zfill(10): v for k, v in raw.items()}

    # Minimal offline list for testing without network access
    return {
        "0000320193": "AAPL",
        "0000789019": "MSFT",
        "0001652044": "GOOGL",
        "0001018724": "AMZN",
        "0001326801": "META",
        "0001045810": "NVDA",
        "0000732834": "V",
        "0001403161": "MA",
        "0000080661": "JNJ",
        "0000019617": "JPM",
        "0001067983": "BRK-B",
        "0001418091": "AVGO",
        "0000040987": "WMT",
        "0000021344": "KO",
        "0000078814": "PEP",
        "0000012927": "MRK",
        "0000002488": "AMD",
        "0000066740": "MCD",
        "0000884905": "DIS",
        "0000016732": "GS",
        "0000040570": "GE",
        "0000029915": "CAT",
        "0000093410": "RTX",
        "0000073309": "MMM",
        "0000093556": "TXN",
        "0001090472": "CRM",
        "0000080424": "JNJ",
        "0000037996": "FDX",
        "0000012927": "MRK",
        "0000723254": "ORCL",
        "0001564590": "SNOW",
        "0001318605": "TSLA",
    }
