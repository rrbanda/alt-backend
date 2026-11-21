from datetime import date
import json

import pytest
from app.research import nasdaq_filings as source


def test_partial_page_cannot_be_published_as_an_empty_day(monkeypatch):
    monkeypatch.setattr(source,"read",lambda *_:json.dumps({"data":{"symbol":"MSFT","totalRecords":10,
        "rows":[{"filed":"11/16/2026","formType":"4"}]}}).encode())
    with pytest.raises(ValueError,match="INDEX_INCOMPLETE"):
        source.issuer("0000789019","MSFT",date(2026,11,19))


def test_matching_form_must_bind_the_same_issuer():
    url="https://app.quotemedia.com/data/downloadFiling?symbol=AAPL&formType=10-Q&ref=1&dateFiled=2026-10-28"
    with pytest.raises(ValueError,match="FILING_BINDING"):
        source.link(url,"app.quotemedia.com","/data/downloadFiling","MSFT",date(2026,10,28))
