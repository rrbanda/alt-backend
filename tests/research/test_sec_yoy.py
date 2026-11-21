from decimal import Decimal
from pathlib import Path

import pytest

from app.brokers.alpaca_order_terms import OrderTerms, vetoes
from app.research.sec_yoy import Export, comparison, extract


def test_skip_ytd_later_restatements_and_ambiguous_comparatives():
    filing = Export.model_validate_json(
        Path("examples/data/sec-yoy/2025-05-02.json").read_bytes()
    ).filings[0]
    factrows = [
        r.model_dump(mode="json")
        | dict(filed="2025-05-02", accn=filing.accession, fp="Q2", form="10-Q")
        for r in filing.facts
    ]
    concept = dict(
        cik=320193,
        taxonomy="us-gaap",
        tag="EarningsPerShareDiluted",
        units={"USD/shares": [*factrows, factrows[1] | dict(val="2.00", accn="later")]},
    )
    row = extract(concept, "AAPL", filing.accession, "2025-03-29")
    assert comparison(row) == (Decimal("1.65"), Decimal("1.53"))
    assert comparison(row.model_copy(update={"facts": row.facts[2:]})) is None
    assert (
        comparison(
            row.model_copy(
                update={"facts": [*row.facts, row.facts[1].model_copy(update={"val": "1.50"})]}
            )
        )
        is None
    )


@pytest.mark.parametrize(
    "entry,stop,reason",
    [
        ("DAY", "GTC", "ALPACA_OTO_INDEPENDENT_TIF_UNSUPPORTED"),
        ("GTC", "GTC", "ORDER_LIFETIMES_OUTSIDE_POLICY"),
        ("DAY", "DAY", "ORDER_LIFETIMES_OUTSIDE_POLICY"),
    ],
)
def test_no_group_tif_silently_changes_an_order(entry, stop, reason):
    assert reason in vetoes(OrderTerms(entry, stop, Decimal(1), Decimal(100), Decimal(90)))
