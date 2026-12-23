"""Synthetic panels for the conformance kit: seeded, offline, shaped like the real panel.

Every stock and instrument follows a random walk with slow regime swings, so trend and
momentum rules both get entries, exits and allocation changes. ``SPY`` is always present (the
simulator reads its closes for regime rules); every instrument a strategy names in its manifest
becomes a column.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from app.strategy_sdk import StrategyManifest
from backtest.swing.data import Panel

START, END = "2015-01-01", "2018-12-31"


def _walk(rng: np.random.Generator, n: int, drift: float, vol: float, start: float) -> np.ndarray:
    phase = rng.uniform(0, 2 * np.pi)
    regime = np.sin(np.arange(n) / rng.uniform(40, 90) + phase) * vol * 0.35
    steps = rng.normal(drift, vol, n) + regime
    return np.asarray(start * np.exp(np.cumsum(steps)))


def synthetic_panel(manifest: StrategyManifest, seed: int = 0, n_stocks: int = 40,
                    start: str = START, end: str = END) -> Panel:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range(start, end)
    n = len(dates)
    spy = _walk(rng, n, 0.0003, 0.010, 200.0)
    closes: dict[str, np.ndarray] = {}
    for sym in manifest.instruments:
        closes[sym] = spy.copy() if sym == "SPY" else _walk(rng, n, 0.0001, 0.006, 80.0)
    if manifest.uses_stock_universe:
        for i in range(n_stocks):
            closes[f"S{i:03d}"] = _walk(rng, n, rng.uniform(-0.0003, 0.0010),
                                        rng.uniform(0.012, 0.025), rng.uniform(20, 150))
    symbols = sorted(closes)
    close = np.column_stack([closes[s] for s in symbols]) if symbols else np.empty((n, 0))
    gap = 1 + rng.normal(0, 0.004, close.shape)
    opens = np.vstack([close[:1], close[:-1] * gap[1:]])
    high = np.maximum(opens, close) * (1 + np.abs(rng.normal(0, 0.006, close.shape)))
    low = np.minimum(opens, close) * (1 - np.abs(rng.normal(0, 0.006, close.shape)))
    volume = rng.uniform(1e6, 2e7, close.shape)
    bil = pd.Series(0.00008, index=dates)
    bench = pd.DataFrame({"SPY": pd.Series(spy, index=dates).pct_change().fillna(0.0),
                          "RSP": pd.Series(spy, index=dates).pct_change().fillna(0.0),
                          "BIL": bil})
    return Panel(dates=dates, symbols=symbols, open=opens, high=high, low=low, close=close,
                 volume=volume, raw_close=close.copy(), spy_close=spy, benchmark_returns=bench,
                 split_sessions={}, last_row=np.full(len(symbols), n - 1), dividends={},
                 instruments=tuple(s for s in manifest.instruments if s in symbols))


def perturb_after(panel: Panel, row: int, seed: int = 1) -> Panel:
    """A copy whose every bar after ``row`` is scaled by random noise (look-ahead probe)."""
    rng = np.random.default_rng(seed)
    n = len(panel.dates)
    scale = np.ones((n, len(panel.symbols)))
    scale[row + 1:] = rng.uniform(0.6, 1.4, (n - row - 1, len(panel.symbols)))
    spy_scale = np.ones(n)
    spy_scale[row + 1:] = rng.uniform(0.6, 1.4, n - row - 1)
    bench = panel.benchmark_returns.copy()
    bench.iloc[row + 1:] = rng.normal(0, 0.02, bench.iloc[row + 1:].shape)
    spy_col = panel.symbols.index("SPY") if "SPY" in panel.symbols else None
    if spy_col is not None:                 # keep the SPY column and the SPY series consistent
        scale[:, spy_col] = spy_scale
    return Panel(dates=panel.dates, symbols=list(panel.symbols), open=panel.open * scale,
                 high=panel.high * scale, low=panel.low * scale, close=panel.close * scale,
                 volume=panel.volume * scale, raw_close=panel.raw_close * scale,
                 spy_close=panel.spy_close * spy_scale, benchmark_returns=bench,
                 split_sessions=dict(panel.split_sessions), last_row=panel.last_row.copy(),
                 dividends=dict(panel.dividends), instruments=panel.instruments)
