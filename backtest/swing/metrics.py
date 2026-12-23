"""Performance metrics and benchmarks for the ALT-SWING-01 trial. Pure (pandas/numpy).

Definitions follow the pre-registration:
- **CAGR:** from the first to the last daily equity, at 252 sessions a year.
- **Max drawdown:** on daily closes.
- **Deflated Sharpe:** Bailey & López de Prado (2014), as Amendment 1 fixes it.
- **Equal-risk passive blend:** w × RSP + (1 − w) × BIL, rebalanced monthly, with w set so its
  max drawdown equals the strategy's.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from statistics import NormalDist

import pandas as pd

from backtest.swing.simulator import Result

TRADING_DAYS = 252
EULER = 0.5772156649015329


def cagr(equity: pd.Series) -> float:
    years = (len(equity) - 1) / TRADING_DAYS
    if years <= 0 or equity.iloc[0] <= 0:
        return float("nan")
    return float((equity.iloc[-1] / equity.iloc[0]) ** (1 / years) - 1)


def max_drawdown(equity: pd.Series) -> float:
    return float((equity / equity.cummax() - 1).min())


def longest_drawdown_days(equity: pd.Series) -> int:
    under = equity < equity.cummax()
    longest = run = 0
    for flag in under:
        run = run + 1 if flag else 0
        longest = max(longest, run)
    return longest


def index_from_returns(returns: pd.Series, start: float = 1.0) -> pd.Series:
    """Equity curve whose first value is ``start`` (the return on the first day is ignored)."""
    r = returns.copy()
    r.iloc[0] = 0.0
    return start * (1 + r).cumprod()


def sharpe_stats(daily_returns: pd.Series) -> dict[str, float]:
    r = daily_returns.dropna()
    n, mu, sd = len(r), float(r.mean()), float(r.std())
    sr = mu / sd if sd > 0 else float("nan")
    return {"n": float(n), "sr": sr, "sharpe_ann": sr * math.sqrt(TRADING_DAYS),
            "skew": float(r.skew()), "kurt": float(r.kurt()) + 3.0}


def deflated_sharpe(stats: dict[str, float], sharpe_ann_variance: float, n_trials: int) -> float:
    """Probability the true Sharpe exceeds the best of ``n_trials`` lucky draws (daily SR)."""
    norm = NormalDist()
    sr_var_daily = max(sharpe_ann_variance, 0.25) / TRADING_DAYS
    sr0 = math.sqrt(sr_var_daily) * ((1 - EULER) * norm.inv_cdf(1 - 1 / n_trials)
                                     + EULER * norm.inv_cdf(1 - 1 / (n_trials * math.e)))
    sr, n, g3, g4 = stats["sr"], stats["n"], stats["skew"], stats["kurt"]
    den = math.sqrt(max(1 - g3 * sr + (g4 - 1) / 4 * sr * sr, 1e-12))
    return float(norm.cdf((sr - sr0) * math.sqrt(n - 1) / den))


def sample_variance(values: Sequence[float]) -> float:
    vals = [v for v in values if not math.isnan(v)]
    if len(vals) < 2:
        return 0.0
    mean = sum(vals) / len(vals)
    return sum((v - mean) ** 2 for v in vals) / (len(vals) - 1)


def blend(rsp: pd.Series, bil: pd.Series, w: float) -> pd.Series:
    """Equity of w × RSP + (1 − w) × BIL, rebalanced to target on each month's first session."""
    values = []
    a, b = w, 1.0 - w
    month = None
    for (day, ra), rb in zip(rsp.items(), bil, strict=True):
        if month is not None:
            a, b = a * (1 + ra), b * (1 + rb)
        ts = pd.Timestamp(str(day))
        if month != (ts.year, ts.month):
            total = a + b
            a, b, month = w * total, (1 - w) * total, (ts.year, ts.month)
        values.append(a + b)
    return pd.Series(values, index=rsp.index)


def equal_risk_blend(rsp: pd.Series, bil: pd.Series, target_drawdown: float) -> tuple[float, pd.Series]:
    """The RSP weight whose blend has max drawdown ``target_drawdown`` (≤ 0), found by bisection."""
    lo, hi = 0.0, 1.0
    if max_drawdown(blend(rsp, bil, hi)) >= target_drawdown:
        return hi, blend(rsp, bil, hi)
    for _ in range(40):
        mid = (lo + hi) / 2
        if max_drawdown(blend(rsp, bil, mid)) >= target_drawdown:
            lo = mid
        else:
            hi = mid
    return lo, blend(rsp, bil, lo)


def regime_only(spy: pd.Series, spy_close: pd.Series, bil: pd.Series, reviews: set[int],
                exit_frac: float = 0.97, sma: int = 200) -> pd.Series:
    """Component report: SPY when the same weekly gate allows entries, else BIL."""
    base = spy_close.rolling(sma).mean()
    in_spy, values, v = False, [], 1.0
    for i in range(len(spy)):
        if i > 0:
            v *= 1 + (spy.iloc[i] if in_spy else bil.iloc[i])
        values.append(v)
        if i in reviews and not math.isnan(base.iloc[i]):
            if spy_close.iloc[i] > base.iloc[i]:
                in_spy = True
            elif spy_close.iloc[i] < exit_frac * base.iloc[i]:
                in_spy = False
    return pd.Series(values, index=spy.index)


def calendar_year_returns(equity: pd.Series) -> dict[int, float]:
    out = {}
    for year, g in equity.groupby(equity.index.year):
        prev = equity[equity.index < g.index[0]]
        start = prev.iloc[-1] if len(prev) else g.iloc[0]
        out[int(year)] = float(g.iloc[-1] / start - 1)
    return out


def trade_stats(result: Result) -> dict[str, float]:
    trades = result.trades
    eq = result.equity
    if not trades:
        return {"trades": 0.0}
    wins = [t for t in trades if t.pnl_usd > 0]
    losses = [t for t in trades if t.pnl_usd <= 0]
    mean_equity = float(eq.mean())
    years = (len(eq) - 1) / TRADING_DAYS
    held = [(pd.Timestamp(t.exit_date) - pd.Timestamp(t.entry_date)).days for t in trades]
    r_mult = [t.pnl_usd / t.risk_usd for t in trades if t.risk_usd > 0]
    # Gross of costs: a normal stop-out is −1R, so only gaps through the stop fall below it.
    gross_r = [(t.exit_price - t.fill) * t.shares / t.risk_usd for t in trades if t.risk_usd > 0]
    return {
        "trades": float(len(trades)),
        "win_rate": len(wins) / len(trades),
        "avg_win_pct_equity": (sum(t.pnl_usd for t in wins) / len(wins) / mean_equity
                               if wins else 0.0),
        "avg_loss_pct_equity": (sum(t.pnl_usd for t in losses) / len(losses) / mean_equity
                                if losses else 0.0),
        "avg_r": sum(r_mult) / len(r_mult) if r_mult else float("nan"),
        "avg_r_gross": sum(gross_r) / len(gross_r) if gross_r else float("nan"),
        "share_gross_worse_than_minus_1r": (sum(1 for r in gross_r if r < -1.01) / len(gross_r)
                                            if gross_r else 0.0),
        "stop_exits": float(sum(t.reason == "stop" for t in trades)),
        "gap_exits_below_stop": float(sum(t.gap_below_stop for t in trades)),
        "avg_holding_calendar_days": sum(held) / len(held),
        "delisting_exits": float(sum(t.reason == "delisted" for t in trades)),
        "turnover_two_way_per_year": ((result.buy_notional + result.sell_notional)
                                      / mean_equity / years if years > 0 else float("nan")),
        "dividends_usd": result.dividends_usd,
        "orders_unfilled": float(result.orders_unfilled),
    }
