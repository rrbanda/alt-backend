from datetime import UTC, datetime
from decimal import Decimal as D
from types import SimpleNamespace
import pytest
from app.services import free_paper as f


def test_handoff_restarts_with_marked_partial_and_other_pending_plan():
    plans = [
        dict(
            id=s,
            asset=s,
            symbol=s,
            scope="paper:test",
            account="fixture",
            limit="100",
            units=n,
            underwriting=dict(feePolicy=f.VERSION),
        )
        for s, n in (("ABC", 45), ("DEF", 42))
    ]
    snap = dict(
        positions=[dict(asset_id="ABC", symbol="ABC", qty="20", market_value="2050")],
        orders=[
            dict(
                asset_id="ABC",
                symbol="ABC",
                side="buy",
                qty="45",
                limit_price="100",
                client_order_id="mom-"
                + f.digest(["paper:test", "fixture", "ABC", "ENTRY", "entry"])[:40],
            )
        ],
    )
    for _ in range(2):
        assert f.handoff_exposure(plans, snap, []) == D(8750)
    book = SimpleNamespace(equity=D(26000), sectorExposure={f.BUCKET: D(8750)})
    with pytest.raises(ValueError, match="LIMIT_EXCEEDED"):
        f.check_batch(book, [dict(sector=f.BUCKET, units=1, limit="20")])
    snap["positions"][0]["market_value"] = "2051"
    assert f.handoff_exposure(plans, snap, []) > 8750
    snap["orders"][0]["qty"] = "46"
    with pytest.raises(ValueError, match="BUY_COMMITMENT"):
        f.handoff_exposure(plans, snap, [])


async def test_missing_identity_skips_before_broker_call(monkeypatch):
    monkeypatch.setattr(f.settings, "ENVIRONMENT", "paper")
    monkeypatch.setattr(f.settings, "TRADING_MODE", "PAPER")
    monkeypatch.setattr(f.settings, "MOMENTUM_VALIDATION_ACCOUNT_ID", "fixture")
    with pytest.raises(ValueError, match="IDENTITY_UNVERIFIED"):
        await f.terms("fixture", "unmapped", "TEST", datetime.now(UTC), {}, "abc")
