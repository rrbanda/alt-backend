"""The SDK simulator + AltSwing01 reproduce the ALT-SWING-01 research simulator exactly.

Scenarios cover entries, stops (including a gap), raised stops, review exits, the regime exit,
delisting, dividends and costs. Identical equity curves and trades prove the SDK refactor
changed nothing.
"""

from __future__ import annotations

from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

from app.strategies.alt_swing_01 import AltSwing01, SwingParams
from app.swing.rules import SwingRules
from backtest.strategy_sim import simulator as new
from backtest.swing import simulator as old
from tests.swing.test_simulator import DATES, N, _panel, _trend, _uptrends

START, END = "2016-02-01", "2017-06-30"


def _scenarios() -> dict[str, dict[str, object]]:
    up = _uptrends()
    gap = {k: v.copy() for k, v in up.items()}
    gap["U4"][int(DATES.searchsorted(pd.Timestamp("2016-05-10"))):] *= 0.7
    delist = {k: v.copy() for k, v in up.items()}
    delist["U3"][int(DATES.searchsorted(pd.Timestamp("2016-07-15"))):] = np.nan
    spy = 100 * 1.0004 ** np.arange(N)
    spy[int(DATES.searchsorted(pd.Timestamp("2016-10-03"))):] *= 0.8
    chop = {f"C{i}": _trend(0.0012) * (1 + 0.08 * np.sin(np.arange(N) / (7 + i))) for i in range(6)}
    return {
        "uptrends": {"closes": up},
        "gap": {"closes": gap},
        "delist": {"closes": delist},
        "regime": {"closes": up, "spy": spy},
        "chop": {"closes": {**up, **chop}},
        "dividends": {"closes": up, "dividends": {4: {300: 1.0, 360: 1.0}, 3: {320: 0.5}}},
    }


@pytest.mark.parametrize("name", list(_scenarios()))
@pytest.mark.parametrize("costs", ["zero", "base"])
def test_sdk_matches_research_simulator(name: str, costs: str) -> None:
    sc = _scenarios()[name]
    panel = _panel(sc["closes"], spy=sc.get("spy"), dividends=sc.get("dividends"))  # type: ignore[arg-type]
    rules = SwingRules(name="T", universe_size=10, max_positions=3)
    params = SwingParams(name="T", universe_size=10, max_positions=3)
    oc = old.BASE_COSTS if costs == "base" else old.Costs(Decimal(0), Decimal(0))
    nc = new.BASE_COSTS if costs == "base" else new.Costs(Decimal(0), Decimal(0))
    a = old.simulate(panel, rules, oc, START, END)
    b = new.simulate(panel, AltSwing01(params), nc, START, END)
    assert a.buy_notional > 0, "scenario must buy"
    pd.testing.assert_series_equal(a.equity, b.equity, check_names=False)
    key = lambda t: (t.symbol, t.entry_date, t.exit_date, t.shares, t.fill, t.exit_price,  # noqa: E731
                     t.reason, round(t.pnl_usd, 6))
    assert [key(t) for t in a.trades] == [key(t) for t in b.trades]
    assert a.buy_notional == b.buy_notional and a.orders_unfilled == b.orders_unfilled
    assert a.dividends_usd == b.dividends_usd
