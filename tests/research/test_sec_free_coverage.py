import httpx
import pytest

from scripts.sec_free_coverage import read_pages


def test_missing_or_stuck_pages_cannot_pass(tmp_path):
    for body, reason in [
        ({"quotes": {"SPY": [{}]}}, "PAGINATION_UNKNOWN"),
        ({"quotes": {"SPY": [{}]}, "next_page_token": "again"}, "REPEATED_PAGE"),
        ({"quotes": {}, "next_page_token": None}, "NO_ROWS"),
        ({"quotes": {"FB": [{}]}, "next_page_token": None}, "SYMBOL_MISMATCH"),
    ]:
        with httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body))
        ) as c:
            with pytest.raises(ValueError, match=reason):
                read_pages(c, "quotes", "SPY", {"asof": "2022-09-16"}, tmp_path)
