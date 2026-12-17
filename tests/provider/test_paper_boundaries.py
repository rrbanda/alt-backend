from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.brokers import alpaca_paper as paper
from app.config import settings


async def test_lost_ack_direct_lookup_never_needs_recent_page_or_resubmission(monkeypatch):
    native=str(uuid4())
    row=dict(id=native,client_order_id="leg")
    monkeypatch.setattr(paper,"verify_account",AsyncMock())
    read=AsyncMock(side_effect=[row,row|{"legs":[]}])
    monkeypatch.setattr(paper,"read",read)
    assert (await paper.matched_order(object(),"leg",None))["id"]==native
    assert read.await_args_list[0].args==("/orders:by_client_order_id",{"client_order_id":"leg"})
    assert read.await_args_list[1].args==(f"/orders/{native}",{"nested":"true"})
    read.side_effect=[row]
    with pytest.raises(HTTPException):
        await paper.matched_order(object(),"leg","different")


@pytest.mark.parametrize(
    "env,mode,url",
    [
        ("live", "PAPER", paper.PAPER),
        ("paper", "LIVE", paper.PAPER),
        ("paper", "PAPER", "https://api.alpaca.markets"),
        ("test", "PAPER", paper.PAPER),
    ],
)
async def test_no_network_for_unqualified_deployment(monkeypatch, env, mode, url):
    for k, v in dict(
        ENVIRONMENT=env,
        TRADING_MODE=mode,
        ALPACA_BASE_URL=url,
        ALPACA_KEY_ID="fixture",
        ALPACA_SECRET_KEY="fixture",
        ALPACA_EXPECTED_ACCOUNT_NUMBER="fixture",
    ).items():
        monkeypatch.setattr(settings, k, v)
    network = AsyncMock()
    monkeypatch.setattr(paper, "run_in_threadpool", network)
    with pytest.raises(HTTPException) as err:
        await paper.identity()
    assert err.value.detail["error"] == "ALPACA_PAPER_NOT_CONFIGURED"
    network.assert_not_called()


async def test_wrong_account_never_reads_positions(monkeypatch):
    read = AsyncMock(return_value={"account_number": "changed", "id": "bad"})
    monkeypatch.setattr(paper, "read", read)
    monkeypatch.setattr(settings, "ALPACA_EXPECTED_ACCOUNT_NUMBER", "expected")
    a = SimpleNamespace(
        method="BROKER_READ", provider="ALPACA", disconnected_at=None, broker_account_ref="bound"
    )
    with pytest.raises(HTTPException) as err:
        await paper.positions(a)
    assert err.value.detail["error"] == "ALPACA_ACCOUNT_MISMATCH"
    read.assert_awaited_once_with("/account")
    a.disconnected_at = True
    with pytest.raises(HTTPException) as err:
        await paper.positions(a)
    assert err.value.detail["error"] == "ACTIVE_ALPACA_BINDING_REQUIRED"
    read.assert_awaited_once()


def test_unknown_partial_and_fill_cannot_be_interchanged():
    leg = SimpleNamespace(instrumentId="asset", legId="leg", requestedUnits="4", role="ENTRY")
    raw = dict(
        asset_id="asset",
        client_order_id="leg",
        side="buy",
        qty="4",
        status="new",
        filled_qty="0",
        updated_at="2026-11-19T10:00:00Z",
    )
    assert paper.order_observation(raw, leg)["status"] == "ACKNOWLEDGED"
    assert paper.order_observation(raw | dict(status="suspended"), leg)["filledUnits"] is None
    assert (
        paper.order_observation(raw | dict(status="partially_filled", filled_qty="1.5"), leg)[
            "remainingUnits"
        ]
        == "2.5"
    )
    for changes in [dict(status="filled"), dict(client_order_id="another"), dict(side="sell")]:
        with pytest.raises(HTTPException):
            paper.order_observation(raw | changes, leg)
