"""AR-002/BT1: exercise the actual request boundary with no network or credentials."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import UUID

import httpx
import pytest

from app import validation_worker as worker


@pytest.mark.parametrize(
    "case,expected",
    [
        ("expired", ["BLOCKED_BEFORE_SUBMISSION"]),
        ("audit_unavailable", ["BLOCKED_BEFORE_SUBMISSION"]),
        ("stale_after_commit", ["BLOCKED_BEFORE_SUBMISSION"]),
        ("ack", ["SUBMISSION_OUTCOME_UNKNOWN", "SUBMITTED_ACKNOWLEDGED"]),
        ("reject", ["SUBMISSION_OUTCOME_UNKNOWN", "REJECTED"]),
        *[
            (c, ["SUBMISSION_OUTCOME_UNKNOWN"])
            for c in (
                "malformed",
                "duplicate",
                "forbidden",
                "rate_limit",
                "server_error",
                "unrelated",
                "filled_reject",
                "wrong_qty",
                "wrong_asset",
                "missing_id",
                "lost",
                "cancelled",
            )
        ],
    ],
)
async def test_entry_outcomes(monkeypatch, caplog, case, expected):
    records = []

    class Sink:
        @asynccontextmanager
        async def begin(self):
            yield self

        async def scalar(self, _, params):
            if case == "audit_unavailable" and params["client"]:
                raise RuntimeError("fixture-private")
            records.append(params.copy())
            return params["ref"]

    trace = worker.EntryTrace("fixture-ticket", asset=str(UUID(int=2)), factory=Sink())

    def recheck():
        if case == "stale_after_commit" and records:
            raise ValueError("fixture-private")

    trace.recheck = recheck
    order = dict(
        client_order_id="fixture-private",
        side="buy",
        symbol="SYN",
        qty="1",
        type="limit",
        order_class="bracket",
        time_in_force="gtc",
        limit_price="10",
        extended_hours=False,
    )
    calls = []

    async def fake(req):
        calls.append(req.method)
        if case == "cancelled":
            raise asyncio.CancelledError()
        if case == "lost":
            raise httpx.ReadTimeout("fixture-private")
        if case == "malformed":
            return httpx.Response(200, content=b"fixture-private")
        errors = dict(duplicate=422, forbidden=403, rate_limit=429, server_error=503)
        body = dict(
            order, id=str(UUID(int=1)), asset_id=str(UUID(int=2)), status="rejected", filled_qty="0"
        )
        if case == "ack":
            body["status"] = "new"
        elif case == "unrelated":
            body["client_order_id"] = "unrelated"
        elif case == "wrong_qty":
            body["qty"] = "2"
        elif case == "wrong_asset":
            body["asset_id"] = str(UUID(int=3))
        elif case == "missing_id":
            del body["id"]
        elif case == "filled_reject":
            body["filled_qty"] = "1"
        return httpx.Response(errors.get(case, 200), json=body)

    client = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    monkeypatch.setattr(worker.httpx, "AsyncClient", lambda **_: client)
    monkeypatch.setattr(worker.s, "ALPACA_KEY_ID", "")
    monkeypatch.setattr(worker.s, "ALPACA_SECRET_KEY", "")
    error = dict(
        expired=ValueError,
        audit_unavailable=RuntimeError,
        stale_after_commit=ValueError,
        lost=httpx.ReadTimeout,
        cancelled=asyncio.CancelledError,
        **dict.fromkeys(
            ("duplicate", "forbidden", "rate_limit", "server_error"), httpx.HTTPStatusError
        ),
    ).get(case)

    async def attempt():
        async with trace.observe():
            await worker._request(
                "POST",
                "",
                json=order,
                entry_trace=trace,
                recheck=lambda: None,
                deadline=(datetime.min if case == "expired" else datetime.max).replace(tzinfo=UTC),
            )

    if error:
        with pytest.raises(error):
            await attempt()
    else:
        await attempt()
    assert calls == ([] if expected[-1] == "BLOCKED_BEFORE_SUBMISSION" else ["POST"])
    assert records[-1]["outcome"] == expected[-1]
    if calls:
        assert records[0]["stage"] == "FINAL_CHECKS_HANDOFF_INTENT"
        assert records[0]["client"] == order["client_order_id"]
        assert records[-1]["stage"] == (
            "HTTP_NO_RESPONSE" if case in ("lost", "cancelled") else "HTTP_RESPONSE"
        )
    assert "fixture-private" not in caplog.text


async def test_cancellation_survives_diagnostic_failure():
    trace = worker.EntryTrace("fixture")

    async def failed(*args):
        raise TimeoutError

    trace.record = failed
    with pytest.raises(asyncio.CancelledError):
        async with trace.observe():
            trace.start()
            raise asyncio.CancelledError
