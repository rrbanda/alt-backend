from datetime import datetime, timedelta
from decimal import Decimal as D

import pytest

from app.research import alt_mom as m
from app.research.decisions import digest
from app.services import standing_sleeve as s


@pytest.mark.parametrize("fault", ["ok", "gap", "foreign", "fees", "inventory", "price"])
def test_replay_latches_intraday_loss_and_recovered_mark(fault):
    start = datetime(2026, 11, 23, 9, 30, tzinfo=m.ET)
    base = dict(at=start.isoformat(), allocation="25000", externalAssets=["legacy"])
    buy = dict(
        id="e1",
        order_id="n1",
        symbol="A",
        activity_type="FILL",
        side="buy",
        qty="10",
        price="100",
        transaction_time=start.isoformat(),
    )

    def raw(at, px):
        return dict(
            native="fixture",
            baselineRef=digest(base),
            at=at.isoformat(),
            holdings={"asset": ["A", "10", str(10 * px)], "legacy": ["EXT", "100", "50000"]},
        )

    history = [
        raw(start, 100),
        raw(start + timedelta(minutes=1), 400),
        raw(start + timedelta(minutes=2), 45),
        raw(start + timedelta(minutes=3), 100),
    ]
    lot = dict(
        executions={"e1": digest(["n1", "10", "100", start.isoformat()])},
        asset="asset",
        ids=["n1"],
        symbol="A",
        owned=D(10),
        fee="1",
        feeRef="statement",
    )
    snap = dict(native="fixture", at=start + timedelta(minutes=3), activities=[buy])
    if fault == "ok":
        mark = s.replay(base, history, snap, [lot])
        assert D(mark["equity"]) == 24999 and D(mark["peakEquity"]) == 28000
        assert mark["dailyLossPaused"] and mark["drawdownLatched"]
        assert D(mark["freeSleeveCash"]) == 23999
        return
    if fault == "gap":
        history.pop(1)
    elif fault == "foreign":
        snap["activities"].append(buy | dict(id="e2"))
    elif fault == "fees":
        lot["feeRef"] = None
    elif fault == "price":
        buy["price"] = "101"
    else:
        history[2]["holdings"]["asset"][1] = "9"
    with pytest.raises(ValueError):
        s.replay(base, history, snap, [lot])
