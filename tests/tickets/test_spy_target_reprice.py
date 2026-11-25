"""Offline commissioning races. No broker client is constructed."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest

from app.services import spy_target_reprice as rp
from app.services.spy_smoke import observation

NOW = datetime(2026, 11, 25, 15, 0, tzinfo=UTC)


@pytest.mark.parametrize("status", [200, 403, 422, 500])
async def test_wire_has_only_one_price_patch_and_no_finality(case, status):
    from scripts.spy_reprice_tick import patch_target

    a, w, q, c, *_ = case
    cmd = rp.proposal(a, w, q, c, NOW)
    body = {k: v for k, v in cmd.items() if k != "order"}
    requests = []

    def exchange(request):
        requests.append(request)
        assert request.method == "PATCH" and request.url.path == "/v2/orders/" + a["target"]
        assert json.loads(request.content) == body
        return httpx.Response(
            status, json={"id": str(uuid4()), "client_order_id": cmd["client_order_id"]}
        )

    async with httpx.AsyncClient(
        base_url="https://paper-api.alpaca.markets/v2/", transport=httpx.MockTransport(exchange)
    ) as client:
        receipt = await patch_target(client, a["target"], body)
    assert len(requests) == 1 and receipt["httpStatus"] == status
    assert receipt["state"] == ("ACK_ONLY" if status == 200 else "RESPONSE_REQUIRES_LOOKUP")


@pytest.fixture
def case():
    key = lambda: str(uuid4())
    a = dict(
        procedure=rp.VERSION,
        symbol="SPY",
        qty=1,
        account="fixture-7e7f",
        smoke="a" * 64,
        asset=key(),
        parent=key(),
        target=key(),
        stop=key(),
        desk="d",
        floor="99.50",
        originalTarget="102",
        originalStop="98",
        validFrom=(NOW - timedelta(minutes=1)).isoformat(),
        validUntil=(NOW + timedelta(hours=1)).isoformat(),
    )
    terms = dict(
        asset=a["asset"], limit="100", target="102", stop="98", quoteAt=a["validFrom"], cash="5000"
    )
    std = dict(
        symbol="SPY",
        asset_id=a["asset"],
        qty="1",
        side="sell",
        extended_hours=False,
        time_in_force="gtc",
        filled_qty="0",
    )
    old = std | dict(id=a["target"], type="limit", status="new", limit_price="102")
    stop = std | dict(id=a["stop"], type="stop", status="held", stop_price="98")
    parent = std | dict(
        id=a["parent"],
        type="limit",
        side="buy",
        status="filled",
        filled_qty="1",
        limit_price="100",
        client_order_id="spy-" + a["smoke"][:40],
        order_class="bracket",
        legs=[old, stop],
    )
    book = dict(
        native=a["account"],
        reconciled=True,
        bookedCash="4900",
        orders=[old],
        positions=[dict(asset_id=a["asset"], symbol="SPY", qty="1", side="long")],
        activities=[
            dict(
                order_id=parent["id"],
                id="buy",
                activity_type="FILL",
                symbol="SPY",
                side="buy",
                price="100",
                qty="1",
                transaction_time=NOW.isoformat(),
            )
        ],
    )
    obs = observation(terms, parent["client_order_id"], parent, book, deepcopy(parent["legs"]))
    w = dict(
        native=a["account"],
        ref=a["smoke"],
        desk="d",
        client=parent["client_order_id"],
        start=NOW.isoformat(),
        end=NOW.isoformat(),
        observation=obs,
        brokerOrders=[parent, old, stop],
        openIds=[old["id"]],
    )
    q = dict(
        bp="100.10", ap="100.12", c=["R"], bx="V", ax="V", bs=1, t=NOW.isoformat(), **{"as": 2}
    )
    clk = dict(is_open=True, timestamp=NOW.isoformat(), next_close="2026-11-25T21:00:00+00:00")
    return a, w, q, clk, terms, parent, book


@pytest.mark.parametrize(
    "change", ["floor", "at_stop", "above_target", "closed", "stale", "after_expiry", "flat"]
)
def test_no_replacement(case, change):
    a, w, q, c, *_ = case
    if change == "floor":
        a["floor"] = "101"
    if change == "at_stop":
        q.update(bp="98", ap="98.01")
    if change == "above_target":
        q.update(bp="103", ap="103.01")
    if change == "closed":
        c["is_open"] = False
    if change == "stale":
        q["t"] = (NOW - timedelta(seconds=3)).isoformat()
    if change == "after_expiry":
        a["validUntil"] = NOW.isoformat()
    if change == "flat":
        w["observation"]["state"] = "FLAT"
    assert rp.proposal(a, w, q, c, NOW) is None


@pytest.mark.parametrize("winner", ["original-target", "original-stop", "neither"])
def test_original_pair_wins_or_still_working_after_attempt(case, winner):
    a, w, q, c, terms, parent, book = case
    cmd = rp.proposal(a, w, q, c, NOW)
    target, stop = parent["legs"]
    if winner != "neither":
        filled = target if winner == "original-target" else stop
        for child in (target, stop):
            child.update(
                status="filled" if child == filled else "canceled",
                filled_qty="1" if child == filled else "0",
            )
        px = "102" if filled is target else "97.50"
        book["activities"].append(
            book["activities"][0] | dict(id="sell", price=px, side="sell", order_id=filled["id"])
        )
        book.update(bookedCash=str(rp.D("4900") + rp.D(px)), positions=[], orders=[])
    obs, link = rp.replacement_read(a, cmd, terms, parent, target, deepcopy(parent["legs"]), book)
    assert link is None and obs["cashTied"]
    assert obs["state"] == ("PROTECTED" if winner == "neither" else "FLAT")


@pytest.mark.parametrize(
    "outcome",
    [
        "working",
        "target",
        "stop",
        "broken_link",
        "old_fill",
        "both_filled",
        "missing_stop",
        "wrong_limit",
        "below_floor",
        "untied_cash",
        "not_flat",
    ],
)
def test_replaced_target_with_original_stop(case, outcome):
    a, w, q, c, terms, parent, book = case
    cmd = rp.proposal(a, w, q, c, NOW)
    old, stop = parent["legs"]
    new = old | dict(
        id=str(uuid4()),
        client_order_id=cmd["client_order_id"],
        replaces=old["id"],
        limit_price=cmd["limit_price"],
    )
    old.update(status="replaced", replaced_by=new["id"])
    parent["legs"] = [new, stop]
    book["orders"] = [new]
    if outcome in ("target", "stop", "both_filled", "below_floor", "untied_cash", "not_flat"):
        exit_ = stop if outcome == "stop" else new
        px = "97" if exit_ is stop else "99" if outcome == "below_floor" else new["limit_price"]
        new.update(status="canceled", filled_qty="0")
        stop.update(status="canceled", filled_qty="0")
        exit_.update(status="filled", filled_qty="1")
        book.update(orders=[], positions=[], bookedCash=str(rp.D("4900") + rp.D(px)))
        book["activities"].append(
            book["activities"][0] | dict(id="sell", side="sell", price=px, order_id=exit_["id"])
        )
    if outcome == "broken_link":
        new["replaces"] = str(uuid4())
    if outcome == "old_fill":
        old["filled_qty"] = "1"
    if outcome == "both_filled":
        stop.update(status="filled", filled_qty="1")
    if outcome == "missing_stop":
        parent["legs"].pop()
    if outcome == "wrong_limit":
        new["limit_price"] = "101.33"
    if outcome == "untied_cash":
        book["bookedCash"] = "1234"
    if outcome == "not_flat":
        book["positions"] = [dict(symbol="SPY", asset_id=a["asset"], side="long", qty="1")]

    def read():
        return rp.replacement_read(a, cmd, terms, parent, old, deepcopy(parent["legs"]), book)

    if outcome not in ("working", "target", "stop", "untied_cash"):
        with pytest.raises(ValueError):
            read()
        return
    obs, link = read()
    assert link["old"] == old["id"] and link["new"] == new["id"] and link["stop"] == stop["id"]
    assert obs["state"] == ("PROTECTED" if outcome == "working" else "FLAT")
    assert obs["cashTied"] == (outcome != "untied_cash")
