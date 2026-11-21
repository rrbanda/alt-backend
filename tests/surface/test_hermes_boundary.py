import json

import httpx
import pytest

from app.config import settings
from app.services import hermes_client


@pytest.mark.parametrize("status,expected",[(200,"Explain the classification gap."),(503,None)])
async def test_harness_transport_contract(monkeypatch,status,expected):
    monkeypatch.setattr(settings,"HERMES_API_URL","https://harness.example/v1")
    monkeypatch.setattr(settings,"HERMES_MODEL","desk-harness")
    monkeypatch.setattr(settings,"HERMES_API_KEY","test-only")
    packet=dict(kind="WEALTH_PLAN",outcome="BLOCKED",reasonCodes=["UNCLASSIFIED_HOLDING"],
                current=True,executionAuthority="NONE",task="EXPLAIN_EVIDENCE_GAPS")
    def handle(req):
        assert str(req.url)=="https://harness.example/v1/chat/completions"
        payload=json.loads(req.content)
        assert payload["model"]=="desk-harness" and json.loads(payload["messages"][0]["content"])==packet
        assert req.headers["Authorization"]=="Bearer test-only"
        return httpx.Response(status,json={"choices":[{"message":{"content":"Explain the classification gap."}}]})
    real=httpx.AsyncClient
    monkeypatch.setattr(hermes_client.httpx,"AsyncClient",lambda **kw:real(transport=httpx.MockTransport(handle),**kw))
    assert await hermes_client.explain(packet)==expected
