"""ALT-SWING-01 portfolio simulator: fills, exits, accounting and the no-look-ahead property.

Synthetic panels only (no data files): every expected number is derivable by hand.
"""

from __future__ import annotations

from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

from app.swing.rules import S1, SwingRules
from backtest.swing.data import Panel
from backtest.swing.simulator import BASE_COSTS, Costs, Simulator, review_rows, simulate

DATES = pd.bdate_range("2015-01-01", "2017-06-30")
N = len(DATES)
ZERO_COSTS = Costs(Decimal(0), Decimal(0))
RULES = SwingRules(name="T", universe_size=10, max_positions=3)


def _panel(closes: dict[str, np.ndarray], *, spy: np.ndarray | None = None,
           volume: float = 2_000_000.0, dividends: dict[int, dict[int, float]] | None = None,
           ) -> Panel:
    symbols = sorted(closes)
    close = np.column_stack([closes[s] for s in symbols])
    last_row = np.array([int(np.flatnonzero(~np.isnan(close[:, i]))[-1]) for i in range(len(symbols))])
    spy_close = spy if spy is not None else 100 * 1.0004 ** np.arange(N)
    bench = pd.DataFrame(0.0, index=DATES, columns=["SPY", "RSP", "BIL"])
    return Panel(dates=DATES, symbols=symbols, open=close.copy(), high=close * 1.01,
                 low=close * 0.99, close=close, volume=np.where(np.isnan(close), np.nan, volume),
                 raw_close=close.copy(), spy_close=spy_close, benchmark_returns=bench,
                 split_sessions={}, last_row=last_row, dividends=dividends or {})


def _trend(daily: float, start: float = 50.0) -> np.ndarray:
    return start * (1 + daily) ** np.arange(N)


def _uptrends() -> dict[str, np.ndarray]:
    return {f"U{i}": _trend(0.0010 + 0.0002 * i) for i in range(5)}


def test_review_rows_are_week_ends() -> None:
    rows = review_rows(DATES)
    assert all(DATES[r].day_of_week == 4 for r in rows[:-1])   # bdate_range: Fridays


def test_buys_strongest_trends_and_accounts_cash() -> None:
    res = simulate(_panel(_uptrends()), RULES, ZERO_COSTS, "2016-02-01", "2017-06-30")
    entries = [e for d in res.decisions.values() for e in d["entries"]]
    assert entries and entries[0].startswith("U4")            # strongest slope ranks first
    assert res.equity.iloc[-1] > res.equity.iloc[0]
    assert (res.invested <= 1.0 + 1e-9).all() and (res.invested >= 0).all()


def test_no_look_ahead_future_bars_do_not_change_past_decisions() -> None:
    base = _uptrends()
    res = simulate(_panel(base), RULES, ZERO_COSTS, "2016-02-01", "2017-06-30")
    cut = int(DATES.searchsorted(pd.Timestamp("2016-09-01")))
    rng = np.random.default_rng(7)
    shocked = {s: np.concatenate([v[:cut + 1], v[cut + 1:] * rng.uniform(0.5, 1.5, N - cut - 1)])
               for s, v in base.items()}
    res2 = simulate(_panel(shocked), RULES, ZERO_COSTS, "2016-02-01", "2017-06-30")
    past = [d for d in res.decisions if pd.Timestamp(d) <= DATES[cut]]
    assert past and all(res.decisions[d] == res2.decisions[d] for d in past)
    upto = res.equity.index <= DATES[cut]
    pd.testing.assert_series_equal(res.equity[upto], res2.equity[upto])


def test_gap_below_stop_exits_at_open_not_stop() -> None:
    closes = _uptrends()
    res = Simulator(_panel(closes), RULES, ZERO_COSTS, "2016-02-01", "2017-06-30").run()
    # Rebuild with a 30% overnight drop in the first bought name, 20 sessions after entry.
    held = next(e.split(":")[0] for d in res.decisions.values() for e in d["entries"])
    entry_day = next(pd.Timestamp(d) for d, v in res.decisions.items()
                     if any(e.startswith(held) for e in v["entries"]))
    gap_row = int(DATES.searchsorted(entry_day)) + 20
    closes[held] = closes[held].copy()
    closes[held][gap_row:] *= 0.7
    res2 = simulate(_panel(closes), RULES, ZERO_COSTS, "2016-02-01", "2017-06-30")
    stops = [t for t in res2.trades if t.symbol == held and t.reason == "stop"]
    assert stops and stops[0].gap_below_stop
    assert stops[0].exit_price == pytest.approx(closes[held][gap_row])


def test_delisted_stock_exits_at_last_close() -> None:
    closes = _uptrends()
    res = simulate(_panel(closes), RULES, ZERO_COSTS, "2016-02-01", "2017-06-30")
    held = next(e.split(":")[0] for d in res.decisions.values() for e in d["entries"])
    entry_day = next(pd.Timestamp(d) for d, v in res.decisions.items()
                     if any(e.startswith(held) for e in v["entries"]))
    last = int(DATES.searchsorted(entry_day)) + 15
    closes[held] = closes[held].copy()
    closes[held][last + 1:] = np.nan
    res2 = simulate(_panel(closes), RULES, ZERO_COSTS, "2016-02-01", "2017-06-30")
    gone = [t for t in res2.trades if t.symbol == held and t.reason == "delisted"]
    assert gone and gone[0].exit_date == DATES[last].date()
    assert gone[0].exit_price == pytest.approx(closes[held][last])


def test_regime_break_exits_everything_and_blocks_entries() -> None:
    spy = 100 * 1.0004 ** np.arange(N)
    crash = int(DATES.searchsorted(pd.Timestamp("2016-10-03")))
    spy[crash:] = spy[crash] * 0.80
    res = simulate(_panel(_uptrends(), spy=spy), RULES, ZERO_COSTS, "2016-02-01", "2017-06-30")
    regime = [t for t in res.trades if t.reason == "regime"]
    assert regime
    later = [d for d, v in res.decisions.items() if pd.Timestamp(d) > DATES[crash] and v["entries"]]
    assert not later                                   # SPY stays below its SMA200 to the end


def test_dividends_credited_to_overnight_holders() -> None:
    closes = _uptrends()
    plain = simulate(_panel(closes), RULES, ZERO_COSTS, "2016-02-01", "2017-06-30")
    held = next(e.split(":")[0] for d in plain.decisions.values() for e in d["entries"])
    col = sorted(closes).index(held)
    entry_day = next(pd.Timestamp(d) for d, v in plain.decisions.items()
                     if any(e.startswith(held) for e in v["entries"]))
    ex_row = int(DATES.searchsorted(entry_day)) + 10
    paid = simulate(_panel(closes, dividends={col: {ex_row: 1.0}}), RULES, ZERO_COSTS,
                    "2016-02-01", "2017-06-30")
    assert paid.dividends_usd > 0
    assert paid.equity.iloc[-1] > plain.equity.iloc[-1]


def test_costs_reduce_equity() -> None:
    free = simulate(_panel(_uptrends()), RULES, ZERO_COSTS, "2016-02-01", "2017-06-30")
    paid = simulate(_panel(_uptrends()), RULES, BASE_COSTS, "2016-02-01", "2017-06-30")
    assert paid.equity.iloc[-1] < free.equity.iloc[-1]


def test_real_rules_variant_runs_on_synthetic_panel() -> None:
    res = simulate(_panel(_uptrends()), S1, BASE_COSTS, "2016-02-01", "2017-06-30")
    assert len(res.equity) > 300 and res.equity.notna().all()


def test_numpy_dividend_rates_convert_exactly() -> None:
    from backtest.swing.simulator import dec
    assert dec(np.float64(0.23)) == Decimal("0.23")
    assert dec(0.1) == Decimal("0.1")
    closes = _uptrends()
    plain = simulate(_panel(closes), RULES, ZERO_COSTS, "2016-02-01", "2017-06-30")
    held = next(e.split(":")[0] for d in plain.decisions.values() for e in d["entries"])
    col = sorted(closes).index(held)
    entry_day = next(pd.Timestamp(d) for d, v in plain.decisions.items()
                     if any(e.startswith(held) for e in v["entries"]))
    ex_row = int(DATES.searchsorted(entry_day)) + 10
    paid = simulate(_panel(closes, dividends={col: {ex_row: np.float64(0.5)}}), RULES,  # type: ignore[dict-item]
                    ZERO_COSTS, "2016-02-01", "2017-06-30")
    assert paid.dividends_usd > 0
