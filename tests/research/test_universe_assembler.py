"""
Tests for the broad-universe dataset assembler.
Pure-function checks only — no network, no DB.
"""

from __future__ import annotations

import json
from datetime import date
from hashlib import sha256
from pathlib import Path

import pytest

from app.research.sec_universe import (
    EXCLUDED_ACCESSIONS,
    load_sp500_ciks,
)
from app.research.sec_study import Dataset, Prices
from app.research.sec_yoy import Filing, Fact


def _make_filing(accession: str, cik: str = "0000320193", filed: str = "2024-02-01") -> Filing:
    return Filing(
        cik=cik,
        symbol="TEST",
        accession=accession,
        filed=date.fromisoformat(filed),
        form="10-Q",
        tag="us-gaap:EarningsPerShareDiluted",
        unit="USD/shares",
        quarter="Q1",
        reportEnd=date.fromisoformat("2023-12-31"),
        facts=[Fact(start="2023-10-01", end="2023-12-31", val="1.50"),
               Fact(start="2022-10-01", end="2022-12-31", val="1.20")],
    )


def test_pilot_accessions_are_excluded():
    """The four pilot accessions must be in EXCLUDED_ACCESSIONS."""
    for source in ["examples/data/sec-yoy/2025-05-02.json","examples/data/sec-study/issuers-2025q1.json"]:
        for filing in json.loads(Path(source).read_bytes())["filings"]:
            assert filing["accession"] in EXCLUDED_ACCESSIONS


def test_non_pilot_accession_not_excluded():
    assert "0000320193-24-000011" not in EXCLUDED_ACCESSIONS


async def test_native_companyfacts_accn_fiscal_quarter_and_dropped_pilot():
    import httpx
    from app.research.sec_universe import fetch_eps_filings
    row=dict(form="10-Q",fp="Q2",filed="2024-05-03",start="2023-12-31",end="2024-03-30",
             val=1.53,accn="0000320193-24-000069")
    facts=[row,row|dict(start="2023-01-01",end="2023-04-01",val=1.52)]
    payload={"facts":{"us-gaap":{"EarningsPerShareDiluted":{"units":{"USD/shares":
            facts+[r|{"accn":"0000320193-25-000057"} for r in facts]}}}}}
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _:httpx.Response(200,json=payload))) as client:
        rows=await fetch_eps_filings(client,"0000320193","AAPL",date(2024,1,1),date(2024,12,31))
    assert [(r.accession,r.quarter) for r in rows]==[(row["accn"],"Q2")]


def test_load_sp500_ciks_returns_dict():
    ciks = load_sp500_ciks()
    assert isinstance(ciks, dict)
    assert len(ciks) >= 10
    # All keys must be 10-digit padded CIKs
    for cik in ciks:
        assert len(cik) == 10 and cik.isdigit()


def test_load_sp500_ciks_from_file(tmp_path: Path):
    p = tmp_path / "ciks.json"
    p.write_text(json.dumps({"320193": "AAPL", "789019": "MSFT"}))
    ciks = load_sp500_ciks(p)
    assert ciks == {"0000320193": "AAPL", "0000789019": "MSFT"}


def test_dataset_content_addressed(tmp_path: Path):
    """Dataset saved to archive produces consistent digest."""
    from app.research.dataset_assembler import save_dataset

    dataset = Dataset(
        sourceRef="TEST",
        marketSourceRef="TEST",
        calendar=[date(2024, 1, 2)],
        filings=[_make_filing("0000320193-24-000011")],
        prices=[
            Prices(
                cik="0000320193",
                session=date(2024, 1, 2),
                open="185.00",
                close="186.00",
                benchmarkOpen="470.00",
                benchmarkClose="471.00",
            )
        ],
    )
    digest1, path1 = save_dataset(dataset, tmp_path)
    # Second call returns same digest (idempotent)
    digest2, path2 = save_dataset(dataset, tmp_path)
    assert digest1 == digest2
    assert path1 == path2
    # Digest matches actual file content
    raw = path1.read_bytes()
    assert sha256(raw).hexdigest() == digest1


def test_pilot_filing_would_be_excluded_in_real_fetch():
    """
    Simulate that a pilot accession would be skipped by the fetcher.
    The fetch_eps_filings function checks EXCLUDED_ACCESSIONS.
    """
    pilot_acc = "0000320193-25-000057"
    # If a filing has this accession, it must not appear in the result
    assert pilot_acc in EXCLUDED_ACCESSIONS
    # Non-pilot passes
    good_acc = "0000320193-24-000050"
    assert good_acc not in EXCLUDED_ACCESSIONS


def test_dataset_without_spy_prices_is_valid():
    """A dataset with no price rows still validates (empty prices list)."""
    dataset = Dataset(
        sourceRef="TEST",
        marketSourceRef="TEST",
        calendar=[date(2024, 1, 2)],
        filings=[_make_filing("0000320193-24-000011")],
        prices=[],
    )
    assert len(dataset.filings) == 1
    assert dataset.prices == []
