from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from app.services.standing_sleeve import raw_sample
from ops.portable import read_boundary as b


async def test_minute_matches_pinned_replay():
    at = datetime.now(UTC)
    snap = dict(
        native="fixture",
        start=at,
        at=at,
        reconciled=True,
        holdings=[],
        orders=[],
        positions=[],
        bookedCash="100",
        buyingPower="100",
        accountEquity="100",
        activities=[],
    )
    book = AsyncMock(return_value=snap)
    ref = raw_sample(snap, {"at": at.isoformat()}, at)
    out = await b.project("observer", {"op": "minute"}, "fixture", book=book)
    assert all(out[k] == ref[k] for k in ("native", "at", "activityRef", "bookRef", "holdings"))
    assert "orders" not in out and "activities" not in out


@pytest.mark.parametrize(
    ("channel", "req"),
    [
        ("capture", {"op": "minute"}),
        ("observer", {"op": "assets", "params": {}}),
        ("capture", {"op": "order", "params": {}}),
        ("capture", {"op": "public", "params": {"url": "https://example.org/"}}),
        ("capture", {"op": "bars", "params": {"feed": "sip", "url": "https://example.org/"}}),
        ("observer", {"op": "minute", "account": "other"}),
    ],
)
async def test_read_scope_rejected_before_transport(channel, req):
    read = AsyncMock()
    book = AsyncMock()
    with pytest.raises(ValueError):
        await b.project(channel, req, "fixture", read=read, book=book)
    read.assert_not_awaited()
    book.assert_not_awaited()


async def test_existing_api_projection_is_account_bound_and_does_not_return_credentials():
    book = AsyncMock(
        return_value=dict(
            native="fixture",
            reconciled=True,
            at=datetime.now(UTC),
            positions=[{"symbol": "FIX", "qty": "1"}],
        )
    )
    with pytest.raises(ValueError):
        await b.project("api", {"op": "positions", "account": "other"}, "fixture", book=book)
    book.assert_not_awaited()
    out = await b.project("api", {"op": "positions", "account": "fixture"}, "fixture", book=book)
    assert set(out) == {"observedAt", "data"} and out["data"] == [{"symbol": "FIX", "qty": "1"}]
