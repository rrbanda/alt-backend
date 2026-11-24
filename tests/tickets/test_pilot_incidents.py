from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

from app.research.decisions import digest
from app.services.pilot_incidents import matches
from scripts import pilot_eligibility as worker


def test_proof_is_bound_to_one_occurrence_account_and_native_lot():
    at = datetime.now(UTC) - timedelta(minutes=1)
    ref = "1" * 64
    reason = "BROKER_BOOK_CHANGED"
    event = dict(event="INCIDENT:" + digest(reason), body={"reason": reason}, at=at)
    flat = dict(
        parent="parent", checkedChildren=["a", "b"], executions={"buy": "one", "sell": "two"}
    )
    obs = flat | dict(state="PROTECTED", cashTied=True, executions={"buy": "one"})
    w = dict(
        ref=ref,
        start=(at + timedelta(seconds=2)).isoformat(),
        end=(at + timedelta(seconds=4)).isoformat(),
        client="spy-" + ref[:40],
        native="bound",
        children=["a", "b"],
        observation=obs,
    )
    body = dict(
        witness=w, ref=ref, event=event["event"], incident=event["body"], occurred=at.isoformat()
    )
    proof = dict(body=body, proof=digest(body))
    assert matches(proof, ref, event, flat, "bound")
    for changed in (
        event | dict(event=event["event"] + ":occ:later"),
        event | dict(at=at + timedelta(seconds=1)),
        event | dict(body={"reason": "OTHER"}),
    ):
        assert not matches(proof, ref, changed, flat, "bound")
    assert not matches(proof, ref, event, flat, "other")
    assert not matches(proof, ref, event, flat | dict(executions={}), "bound")
    assert not matches(proof, ref, event, flat | dict(parent="other"), "bound")


async def test_backoff_retries_only_read_failures(monkeypatch):
    read = AsyncMock(side_effect=httpx.ReadTimeout("fixture"))
    monkeypatch.setattr(worker, "witness", read)
    delay = AsyncMock()
    monkeypatch.setattr(worker.asyncio, "sleep", delay)
    with pytest.raises(httpx.ReadTimeout):
        await worker.retry_witness(None, {"s": "scope", "n": "native"}, "desk")
    assert read.await_count == 3 and [c.args for c in delay.await_args_list] == [(1,), (2,)]
    read.reset_mock()
    read.side_effect = ValueError("HISTORICAL_AAPL_ORDER_IDENTIFIED")
    with pytest.raises(ValueError, match="HISTORICAL_AAPL"):
        await worker.retry_witness(None, {"s": "scope", "n": "native"}, "desk")
    assert read.await_count == 1
