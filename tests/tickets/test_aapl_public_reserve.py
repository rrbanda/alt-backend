from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from app.config import settings
from app.services import aapl_public_reserve as model
from app.services.instrument_underwriting import RecordV2, priced_terms


async def test_public_estimate_cannot_certify_swing_or_an_account_rate(monkeypatch):
    n, a = str(uuid4()), str(uuid4())
    at = datetime(2026, 11, 23, 14, 45, tzinfo=UTC)
    monkeypatch.setattr(settings, "ALPACA_EXPECTED_ACCOUNT_NUMBER", "fixture")

    async def sources(t):
        return t, "c" * 64

    monkeypatch.setattr(model, "sources", sources)

    async def read(path):
        return {
            "/account": dict(
                account_number="fixture",
                id=n,
                status="ACTIVE",
                account_blocked=False,
                trading_blocked=False,
                trade_suspended_by_user=False,
            ),
            "/assets/" + a: dict(
                id=a,
                symbol="AAPL",
                name="Apple Inc. Common Stock",
                exchange="NASDAQ",
                status="active",
                tradable=True,
                **{"class": "us_equity"},
            ),
        }[path]

    terms = await model.resolve(n, a, "AAPL", at, read=read)
    assert terms["accountFeePlan"] == "UNVERIFIED" and terms["regulatoryTickUsd"] is None
    with pytest.raises(ValueError):
        RecordV2.model_validate(terms)
    priced = priced_terms(terms, Decimal("342.56"), 1)
    assert Decimal(priced["feeUsd"]) == Decimal(".06")
    assert priced["feeReserveBasis"]["chargeEstimatesUsd"] == {
        "SEC": "0.02",
        "TAF": "0",
        "CAT": "0.02",
        "COMMISSION": "0.02",
    }
    with pytest.raises(ValueError):
        priced_terms(terms, Decimal("342.56"), 2)


def test_daily_posted_fee_not_allocated_twice_or_from_a_model():
    fill = dict(id="f", activity_type="FILL", transaction_time="2026-11-23T15:00:00Z")
    fee = dict(
        id="charge",
        activity_type="FEE",
        activity_sub_type="REG",
        status="executed",
        currency="USD",
        date="2026-11-23",
        net_amount="-0.03",
    )
    assert model.posted_daily([fill], {"f"})["postedFeesToDateUsd"] == "0"
    assert model.posted_daily([fill, fee, fee], {"f"})["postedFeesToDateUsd"] == "0.03"
    assert (
        model.posted_daily([fill, fee, fill | {"id": "outside"}], {"f"})["postedFeesToDateUsd"]
        is None
    )
