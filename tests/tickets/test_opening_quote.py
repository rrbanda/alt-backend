from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.brokers import alpaca_paper, opening_quote


@pytest.mark.parametrize(
    "bad,reason",
    [
        (None, None),
        ("page", "OPENING_TRADE_COVERAGE_INCOMPLETE"),
        ("stale", "FRESH_REGULAR_OPENING_QUOTE_REQUIRED"),
    ],
)
async def test_opening_reader_checks_entitled_feed_primary_print_and_quote(
    monkeypatch, bad, reason
):
    now = datetime.now(UTC)
    key = str(uuid4())

    async def identity(_):
        pass

    async def read(path, params=None, **kw):
        if path.startswith("/assets/"):
            return dict(
                id=key,
                symbol="EX",
                tradable=True,
                status="active",
                exchange="NYSE",
                **{"class": "us_equity"},
            )
        assert kw["market"] and params["feed"] == "sip"
        if path.endswith("/trades"):
            return dict(
                symbol="EX",
                next_page_token="more" if bad == "page" else None,
                trades=[
                    dict(
                        t=(now - timedelta(seconds=20)).isoformat(), i=1, s=30, p=82, x="N", c=["O"]
                    )
                ],
            )
        return dict(
            symbol="EX",
            quote={
                "t": (now - timedelta(seconds=15) if bad == "stale" else now).isoformat(),
                "bp": 81,
                "ap": 82,
                "bs": 1,
                "as": 1,
                "c": ["R"],
            },
        )

    monkeypatch.setattr(alpaca_paper, "verify_account", identity)
    monkeypatch.setattr(alpaca_paper, "read", read)
    call = opening_quote.read_opening(
        None, key, "EX", "N", (now - timedelta(seconds=30), now + timedelta(hours=5))
    )
    if reason:
        with pytest.raises(HTTPException) as err:
            await call
        assert err.value.detail["error"] == reason
    else:
        quote = await call
        assert quote.instrument_id == key and quote.opening_price == 82 and quote.ask == 82
