"""The SDK's D2 makes the live allocator's decision (``app.allocator.d2.decide``) every month.

On the real 2016-2026 data the SDK run also reproduces all 120 monthly target weights of the
adoption trial (T-2026-12-21-goal-portfolios). Its CAGR differs from the trial's only because
the trial engine holds constant weights each day (an implicit free daily rebalance) while the
SDK holds whole shares that drift until the month-end rebalance, as the live account does.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, timedelta

import numpy as np
import pytest

from app.allocator import d2 as live
from app.strategies.d2_balanced_trend import D2BalancedTrend, D2Params
from app.strategy_sdk import CASH, Bars, Calendar

SESSIONS = [date(2020, 1, 1) + timedelta(days=i) for i in range(900)]
SESSIONS = [d for d in SESSIONS if d.weekday() < 5]


class _View:
    def __init__(self, row: int, closes: dict[str, np.ndarray]) -> None:
        self._row, self._closes = row, closes
        self._cal = Calendar(SESSIONS)

    @property
    def day(self) -> date:
        return SESSIONS[self._row]

    @property
    def calendar(self) -> Calendar:
        return self._cal

    def closes(self, symbol: str) -> Sequence[float]:
        return self._closes[symbol][: self._row + 1].tolist()  # type: ignore[no-any-return]

    def bars(self, symbol: str) -> Bars | None:
        return None

    def stock_universe(self) -> Sequence[str]:
        return []

    def history_length(self, symbol: str) -> int:
        return self._row + 1

    def sessions_until_split(self, symbol: str) -> int | None:
        return None


def _walk(rng: np.random.Generator, drift: float) -> np.ndarray:
    steps = rng.normal(drift, 0.012, len(SESSIONS))
    regime = np.sin(np.arange(len(SESSIONS)) / 60.0) * 0.004   # trends that turn, so signals flip
    return np.asarray(100 * np.exp(np.cumsum(steps + regime)))


@pytest.mark.parametrize("seed", range(5))
def test_sdk_d2_matches_live_rule(seed: int) -> None:
    rng = np.random.default_rng(seed)
    closes = {"SPY": _walk(rng, 0.0003), "IEF": _walk(rng, 0.0)}
    strategy = D2BalancedTrend(D2Params(sleeves=live.SLEEVES, min_history=live.SMA_DAYS))
    decided = flips = 0
    last: dict[str, float] | None = None
    for row in range(len(SESSIONS) - 1):
        view = _View(row, closes)
        out = strategy.decide(view, book=None)  # type: ignore[arg-type]
        decide_today = view.calendar.is_last_of_month(SESSIONS[row + 1])
        if row + 1 < live.SMA_DAYS or not decide_today:
            assert out.rebalance is None
            continue
        expected, _ = live.decide({s: view.closes(s) for s in live.SIGNAL_SYMBOLS})
        assert out.rebalance is not None
        got = {(live.CASH if k == CASH else k): w for k, w in out.rebalance.weights.items()}
        assert got == pytest.approx(expected), SESSIONS[row]
        decided += 1
        flips += last is not None and got != last
        last = got
    assert decided >= 20 and flips >= 2, "scenario must rebalance and change allocation"
