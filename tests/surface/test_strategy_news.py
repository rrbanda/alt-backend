from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException

from app.services import news_review


@pytest.mark.parametrize("case", ["failed", "empty", "invalid", "filtered", "mixed"])
async def test_issuer_news_reason(case, monkeypatch):
    at = datetime.now(UTC)
    r = dict(
        id=1,
        symbols=["EX"],
        headline="Issuer event",
        created_at=at.isoformat(),
        updated_at=at.isoformat(),
    )
    filters = [
        r | dict(symbols=["OTHER"]),
        r | dict(updated_at=(at + timedelta(seconds=1)).isoformat()),
        r | dict(headline=" "),
    ]

    async def read(*args, **kwargs):
        if case == "failed":
            raise HTTPException(503)
        return {
            "news": {"empty": [], "invalid": None, "filtered": filters, "mixed": filters + [r]}[
                case
            ]
        }

    monkeypatch.setattr(news_review.market, "read", read)
    evidence, d = await news_review.review("EX", at)
    assert (
        d["returned"]
        == {"failed": None, "empty": 0, "invalid": None, "filtered": 3, "mixed": 4}[case]
    )
    assert (
        d["outcome"]
        == {
            "failed": "NEWS_SOURCE_FAILED",
            "empty": "NEWS_NONE_RETURNED",
            "invalid": "NEWS_SOURCE_RESPONSE_INVALID",
            "filtered": "NEWS_FILTERED_OUT",
            "mixed": "NEWS_ELIGIBLE",
        }[case]
    )
    assert len(evidence) == d["eligible"] == int(case == "mixed")
    if case in {"filtered", "mixed"}:
        assert d["exclusions"] == dict(
            ISSUER_NOT_TAGGED=1, OUTSIDE_TIME_WINDOW=1, HEADLINE_MISSING=1
        )
