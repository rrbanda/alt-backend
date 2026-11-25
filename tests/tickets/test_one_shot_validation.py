from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from uuid import uuid4

import pytest

from app.research.decisions import digest
from app.services.one_shot_validation import enforce_command, freeze_terms


def case():
    now = datetime(2026, 11, 27, 15, 1, tzinfo=UTC)
    a = dict(
        id=str(uuid4()), symbol="GILD", tradable=True, status="active", **{"class": "us_equity"}
    )
    q = dict(
        symbol="GILD",
        quote=dict(
            t=now.isoformat(), bp="119.99", ap="120", c=["R"], bs=1, bx="V", ax="V", **{"as": 1}
        ),
    )
    kw = dict(
        native=str(uuid4())[:-4] + "7e7f",
        desk="fixture",
        image="sha256:" + "a" * 64,
        epoch=1,
        asset=a,
        quote=q,
        market_clock=dict(
            is_open=True, timestamp=now.isoformat(), next_close="2026-11-27T18:00:00Z"
        ),
        now=now,
        ceiling="130",
        fee=".06",
    )
    return kw


def test_review_exact_economics_and_consumed_attempt():
    kw = case()
    a = freeze_terms(**kw)
    t = kw["now"]
    assert a["stop"] == "118.80" and D(a["target"]) == D("122.40")
    book = dict(
        ask=D(120),
        bid=D("119.99"),
        owned=0,
        workingIds=[],
        quoteUntil=t + timedelta(seconds=2),
        isOpen=True,
    )
    cmd = dict(kind="ENTRY", limit=a["entryLimit"], qty=1)
    enforce_command(a, digest(a), cmd, now=t, book=book, claims={})
    for claims, b in [
        ({"old": cmd}, book),
        ({}, book | dict(ask=D("120.01"))),
        ({}, book | dict(owned=1)),
    ]:
        with pytest.raises(ValueError):
            enforce_command(a, digest(a), cmd, now=t, book=b, claims=claims)
    for kind in ("CLOSE", "OCO", "CANCEL_GROUP"):
        with pytest.raises(ValueError, match="NATIVE_EXIT_ONLY"):
            enforce_command(a, digest(a), {"kind": kind}, now=t, book=book, claims={})


def test_cancel_never_after_fill_or_uncertain_ack():
    kw = case()
    a = freeze_terms(**kw)
    t = kw["now"]
    oid = str(uuid4())
    p = dict(
        id=oid,
        client_order_id="fixture-entry",
        asset_id=a["asset"],
        symbol="GILD",
        qty="1",
        filled_qty="0",
        status="new",
        order_class="bracket",
        side="buy",
    )
    book = dict(orders={"fixture-entry": p}, activities=[], owned=0, workingIds=[oid])
    seen = {"fixture-entry": {"kind": "ENTRY"}}

    def check(seconds, book=book, claims=seen):
        enforce_command(
            a,
            digest(a),
            dict(kind="CANCEL_PARENT", key=oid),
            now=t + timedelta(seconds=seconds),
            book=book,
            claims=claims,
            first_attempt_at=t,
        )

    check(120)
    for seconds, b, c in [
        (119, book, seen),
        (121, book | dict(owned=1), seen),
        (121, book | dict(orders={}), seen),
        (121, book, seen | {"cancel": {"kind": "CANCEL_PARENT"}}),
        (121, book | dict(activities=[dict(order_id=oid)]), seen),
    ]:
        with pytest.raises(ValueError):
            check(seconds, b, c)


@pytest.mark.parametrize(
    "bad",
    [
        "market",
        "stale_quote",
        "stale_clock",
        "holiday",
        "ceiling",
        "risk",
        "symbol",
        "halt",
        "image",
    ],
)
def test_no_review_from_stale_or_ineligible_inputs(bad):
    kw = case()
    if bad == "market":
        kw["market_clock"]["is_open"] = False
    elif bad == "stale_quote":
        kw["quote"]["quote"]["t"] = (kw["now"] - timedelta(seconds=3)).isoformat()
    elif bad == "stale_clock":
        kw["market_clock"]["timestamp"] = (kw["now"] - timedelta(seconds=3)).isoformat()
    elif bad == "holiday":
        kw["now"] -= timedelta(days=1)
    elif bad == "ceiling":
        kw["ceiling"] = "251"
    elif bad == "risk":
        kw["fee"] = "3"
    elif bad == "symbol":
        kw["asset"]["symbol"] = "SPY"
    elif bad == "halt":
        kw["asset"]["tradable"] = False
    else:
        kw["image"] = "latest"
    with pytest.raises(ValueError):
        freeze_terms(**kw)
