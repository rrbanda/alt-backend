import json
from datetime import date, timedelta
from hashlib import sha256

import pytest

from app.services.sec_sessions import entry_window
from scripts import free_plan_openings as free


def test_delay_includes_the_entire_query_horizon(monkeypatch, tmp_path):
    op, cl = entry_window(date(2022, 7, 1))
    item = dict(
        filed="2022-07-01",
        sessionOpen=op.isoformat(),
        sessionClose=cl.isoformat(),
        status="EPS_AND_COVER_MATCH",
        originalReview={"classes": [["common", "EX", "NYSE"]]},
    )

    def no_read(*a, **kw):
        pytest.fail("requested data before it was free")

    assert (
        free.sandbox_check(None, item, tmp_path, no_read, op + timedelta(minutes=17))["state"]
        == "WAITING_FOR_FREE_DATA"
    )

    def inspect(*a, **kw):
        return dict(
            state="PRICE_CHECK_PASSED", firstQuote={"t": (op + timedelta(seconds=60)).isoformat()}
        )

    monkeypatch.setattr(free, "inspect", inspect)
    assert (
        free.sandbox_check(None, item, tmp_path, no_read, op + timedelta(minutes=18))["state"]
        == "OPENING_WINDOW_MISSED"
    )


def test_cache_rejects_modified_incomplete_and_wrong_symbol_pages(tmp_path):
    raw = json.dumps(
        {"quotes": {"EX": [{"t": "2022-07-05T13:30:01Z"}]}, "next_page_token": "more"}
    ).encode()
    h = sha256(raw).hexdigest()
    path = tmp_path / f"{h}.json"
    path.write_bytes(raw)
    params = {"start": "2022-07-05T13:30:00Z", "end": "2022-07-05T13:30:10Z"}
    for symbol, reason in [("EX", "INCOMPLETE_PAGE_CHAIN"), ("OTHER", "CACHED_QUERY_MISMATCH")]:
        with pytest.raises(ValueError, match=reason):
            free.archived_reader(tmp_path, [h])(None, "quotes", symbol, params, tmp_path)
    path.write_bytes(b"{}")
    with pytest.raises(ValueError, match="EVIDENCE_DIGEST_MISMATCH"):
        free.archived_reader(tmp_path, [h])(None, "quotes", "EX", params, tmp_path)
