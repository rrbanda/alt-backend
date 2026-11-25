from datetime import UTC, datetime
from decimal import Decimal as D
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.config import settings
from app.research.decisions import digest
from app.services.validation_book import account_sample
from app.validation_worker import disposition, wire


@pytest.mark.parametrize(
    "code,expected_calls",
    [
        ("ALPACA_READ_TRANSPORT_UNAVAILABLE", 2),
        ("ALPACA_AUTH_FAILED", 1),
        ("ALPACA_ACCOUNT_MISMATCH", 1),
        ("ALPACA_RATE_LIMITED", 1),
    ],
)
async def test_book_drops_incomplete_attempts(monkeypatch, code, expected_calls):
    from app.services import validation_book as book

    paths = []

    class Interrupted:
        def __init__(self):
            paths.append([])
            self.seen = paths[-1]

        async def __call__(self, path, *args, **kwargs):
            self.seen.append(path)
            if path == "/account":
                return {}
            raise HTTPException(503, {"error": code})

        def close(self):
            self.seen.append("closed")

    monkeypatch.setattr(book.p, "BookReader", Interrupted)
    monkeypatch.setattr(book.p, "check_identity", lambda a, n: None)
    with pytest.raises(HTTPException):
        await account_sample("fixture")
    assert paths == [["/account", "/account/configurations", "closed"]] * expected_calls


def test_one_share_native_target_reconciles_and_requires_final_costs(monkeypatch):
    native, asset = str(uuid4()), str(uuid4())
    monkeypatch.setattr(settings, "MOMENTUM_VALIDATION_ACCOUNT_ID", native)
    terms = dict(
        native=native,
        scope=settings.gate_scope,
        desk="fixture",
        profile="ALT_MOM_PAPER_VALIDATION_V1",
        order=dict(
            kind="MECHANICAL",
            qty=1,
            side="buy",
            orderClass="bracket",
            extendedHours=False,
            tif="gtc",
            exitPolicy="NATIVE_STOP_TARGET_CANCEL_UNFILLED",
            target="110",
            limit="100",
            stop="95",
            symbol="EX",
            asset=asset,
        ),
    )
    w = wire("pv-" + digest(terms)[:40], terms)
    assert w["take_profit"] == {"limit_price": "110"} and w["order_class"] == "bracket"
    common = dict(
        qty="1",
        filled_qty="0",
        asset_id=asset,
        symbol="EX",
        status="new",
        extended_hours=False,
        time_in_force="gtc",
    )
    tp = common | dict(id=str(uuid4()), type="limit", limit_price="110", side="sell")
    sl = common | dict(id=str(uuid4()), type="stop", stop_price="95", side="sell")
    parent = common | dict(
        id=str(uuid4()), filled_qty="1", status="filled", side="buy", legs=[tp, sl]
    )

    def fill(o, price):
        return dict(
            order_id=o["id"],
            id=str(uuid4()),
            qty="1",
            symbol="EX",
            side=o["side"],
            price=price,
            activity_type="FILL",
            transaction_time=datetime.now(UTC).isoformat(),
        )

    snap = dict(
        positions=[dict(qty="1", asset_id=asset)],
        orders=[tp, sl],
        bookedCash="24900",
        activities=[fill(parent, "100")],
    )
    assert disposition(parent, terms, snap)["state"] == "PROTECTED"
    sl["status"] = "held"
    assert disposition(parent, terms, snap)["state"] == "UNPROTECTED_INCIDENT"
    sl["status"] = "canceled"
    tp.update(status="filled", filled_qty="1")
    snap.update(positions=[], orders=[], bookedCash="25010")
    snap["activities"].append(fill(tp, "110"))
    result = disposition(parent, terms, snap)
    assert (
        result["state"] == "CLOSED"
        and D(result["grossUsd"]) == 10
        and result["realizedNetUsd"] is None
    )


async def test_cash_book_caps_margin_and_rejects_unexplained_movement(monkeypatch):
    native = str(uuid4())
    monkeypatch.setattr(settings, "ALPACA_EXPECTED_ACCOUNT_NUMBER", "sim")
    a = dict(
        id=native,
        account_number="sim",
        cash="40000",
        buying_power="160000",
        equity="40000",
        currency="USD",
        account_blocked=False,
        trade_suspended_by_user=False,
        trading_blocked=False,
        status="ACTIVE",
    )

    async def read(path, *args, **kw):
        return {
            "/account": a,
            "/positions": [],
            "/orders": [],
            "/account/configurations": {"suspend_trade": False},
            "/account/activities": [
                dict(
                    id="f",
                    date="2026-11-20",
                    status="executed",
                    activity_type="CSD",
                    currency="USD",
                    net_amount="40000",
                )
            ],
        }[path]

    assert D((await account_sample(native, read=read))["availableCash"]) == 40000
    a["buying_power"] = "45"
    assert D((await account_sample(native, read=read))["availableCash"]) == 45
    a["cash"] = "39999"
    with pytest.raises(ValueError, match="CASH_NOT_RECONCILED"):
        await account_sample(native, read=read)


@pytest.mark.parametrize(
    "case,expected_attempts",
    [
        ("stable_retry", 2),
        ("stable_third", 3),
        ("moves_all", 3),
        ("cash_moves", 1),
        ("different_history", 2),
        ("changed_third", 3),
    ],
)
async def test_market_marks_retry_only_a_whole_consistent_book(
    monkeypatch, case, expected_attempts
):
    from app.services import validation_book as book

    native = str(uuid4())
    monkeypatch.setattr(settings, "ALPACA_EXPECTED_ACCOUNT_NUMBER", "fixture")
    attempts = []

    class Reader:
        def __init__(self):
            attempts.append([])
            self.calls = attempts[-1]

        def close(self):
            pass

        async def __call__(self, path, params=None, *, shape=dict):
            self.calls.append(path)
            if path == "/account":
                end = self.calls.count(path) == 2
                moved = (
                    len(attempts) == 1
                    or case == "moves_all"
                    or case in ("stable_third", "changed_third")
                    and len(attempts) <= 2
                )
                change = end and moved
                return dict(
                    id=native,
                    account_number="fixture",
                    cash="30001" if change and case == "cash_moves" else "30000",
                    equity="29998" if not end and moved else "30000",
                    buying_power="60000",
                    status="ACTIVE",
                    currency="USD",
                    account_blocked=False,
                    trading_blocked=False,
                    trade_suspended_by_user=False,
                )
            if path == "/account/configurations":
                return {"suspend_trade": False}
            if path == "/account/activities":
                return [
                    dict(
                        id="other"
                        if (
                            case == "different_history"
                            and len(attempts) == 2
                            or case == "changed_third"
                            and len(attempts) == 3
                        )
                        else "funding",
                        activity_type="CSD",
                        date="2026-11-20",
                        net_amount="30000",
                        status="executed",
                        currency="USD",
                    )
                ]
            assert path in ("/positions", "/orders")
            return []

    monkeypatch.setattr(book.p, "BookReader", Reader)
    if case in ("stable_retry", "stable_third"):
        assert (await book.account_sample(native))["reconciled"] is True
    else:
        expected = {"cash_moves": "BROKER_CASH_CHANGED", "moves_all": "BROKER_VALUATION_MOVED"}
        with pytest.raises(ValueError, match=expected.get(case, "BROKER_ECONOMIC_BOOK_CHANGED")):
            await book.account_sample(native)
    assert len(attempts) == expected_attempts and all(c.count("/account") == 2 for c in attempts)
