"""Synthetic threshold/vintage controls; no provider or worker traffic."""

from datetime import timedelta
from decimal import Decimal as D

import pytest

from app.research import alt_mom as m
from tests.research.test_alt_mom import batch


@pytest.mark.parametrize("delta,passes", [(D("0"), False), (D(".01"), True), (D("-.01"), False)])
def test_strict_regime(delta, passes):
    b = batch()
    spy = [
        r.model_copy(update=dict(open=D(100), high=D(101), low=D(99), close=D(100))) for r in b.spy
    ]
    spy[-1] = spy[-1].model_copy(update={"close": D(100) + delta})
    r = m.scan(b.model_copy(update={"spy": tuple(spy)}))
    assert bool(r["ranked"]) is passes
    assert all(("SPY_REGIME" not in row["reasons"]) == passes for row in r["evaluated"])


@pytest.mark.parametrize("bad", ["missing", "future", "wrong_session", "empty"])
def test_invalid_spy_is_failed_input_not_no_signal(bad):
    b = batch()
    s = list(b.spy)
    if bad == "missing":
        s.pop(50)
    elif bad == "future":
        s[-1] = s[-1].model_copy(update={"knownAt": b.decisionAt + timedelta(seconds=1)})
    elif bad == "wrong_session":
        s[-1] = s[-2]
    else:
        s = []
    with pytest.raises(ValueError, match="BAR_COVERAGE_OR_VINTAGE_INVALID"):
        m.scan(b.model_copy(update={"spy": tuple(s)}))


@pytest.mark.parametrize("bad,reason", [("rs", "RELATIVE_STRENGTH"), ("price", "NO_BREAKOUT")])
def test_valid_regime_does_not_override_stock_filters(bad, reason):
    b = batch()
    s = b.securities[0]
    bars = list(s.bars)
    if bad == "rs":
        x = bars[-127]
        bars[-127] = x.model_copy(update=dict(open=D(115), low=D(114), high=D(116), close=D(115)))
    else:
        bars[-1] = bars[-1].model_copy(
            update=dict(open=bars[-2].close, low=bars[-2].low, close=bars[-2].close)
        )
    r = m.scan(b.model_copy(update={"securities": (s.model_copy(update={"bars": tuple(bars)}),)}))
    assert r["ranked"] == [] and reason in r["evaluated"][0]["reasons"]
