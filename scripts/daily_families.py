"""Pre-registered daily-bar screens: weekly large-cap reversal (R) and ETF trend (T).

Implements alt-data docs/preregistrations/PR-2026-12-21-daily-reversal-and-trend.md
exactly; change the rules there first, never here alone.

    BACKTEST_DATA_DIR=... python scripts/daily_families.py dev       # 2016-01-04..2023-12-29
    BACKTEST_DATA_DIR=... python scripts/daily_families.py holdout   # 2024-01-02..2026-12-18

Reads the Alpaca SIP daily cache (adjusted daily/, unadjusted daily_raw/, assets.parquet).
Research only: nothing in the trading path imports this.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd

DATA = Path(os.environ.get("BACKTEST_DATA_DIR", "backtest_data"))
WINDOWS = {"dev": ("2016-01-04", "2023-12-29"), "holdout": ("2024-01-02", "2026-12-18")}
ETFS = ["SPY", "QQQ", "IWM", "EFA", "EEM", "TLT", "IEF", "LQD", "HYG", "GLD", "VNQ", "DBC"]
N_TRIALS = 6
EULER = 0.5772156649


# ── data ──────────────────────────────────────────────────────────────────────

def load(end: str) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, set[str]]:
    years = range(2015, int(end[:4]) + 1)
    adj = pd.concat([pd.read_parquet(DATA / "daily" / f"{y}.parquet",
                                     columns=["symbol", "date", "close", "volume"])
                     for y in years if (DATA / "daily" / f"{y}.parquet").exists()])
    raw = pd.concat([pd.read_parquet(DATA / "daily_raw" / f"{y}.parquet")
                     for y in years if (DATA / "daily_raw" / f"{y}.parquet").exists()])
    for df in (adj, raw):
        df["date"] = pd.to_datetime(df["date"]).dt.tz_localize(None).dt.normalize()
    adj = adj[adj.date <= end].drop_duplicates(["date", "symbol"])
    raw = raw[raw.date <= end].drop_duplicates(["date", "symbol"])
    close = adj.pivot(index="date", columns="symbol", values="close").astype(float)
    volume = adj.pivot(index="date", columns="symbol", values="volume").astype(float)
    rclose = raw.pivot(index="date", columns="symbol", values="close").astype(float)
    rclose = rclose.reindex(index=close.index, columns=close.columns)
    assets = pd.read_parquet(DATA / "assets.parquet")
    etf = set(assets.loc[assets.is_etf.astype(bool), "symbol"])
    return close, volume, rclose, etf


# ── statistics ────────────────────────────────────────────────────────────────

def sharpe_stats(r: pd.Series, periods: int) -> dict[str, float]:
    r = r.dropna()
    n, mu, sd = len(r), r.mean(), r.std()
    sr = mu / sd if sd > 0 else float("nan")
    skew, kurt = float(r.skew()), float(r.kurt()) + 3.0
    return {"n": n, "mean": mu, "t": sr * math.sqrt(n) if n else float("nan"),
            "sharpe_ann": sr * math.sqrt(periods), "sr": sr, "skew": skew, "kurt": kurt}


def deflated_sharpe(st: dict[str, float], sr_var: float, n_trials: int = N_TRIALS) -> float:
    """Bailey & Lopez de Prado (2014). sr_var = variance of per-period Sharpe across trials."""
    from statistics import NormalDist

    norm = NormalDist()
    sr0 = math.sqrt(max(sr_var, 1e-12)) * ((1 - EULER) * norm.inv_cdf(1 - 1 / n_trials)
                                           + EULER * norm.inv_cdf(1 - 1 / (n_trials * math.e)))
    sr, n, g3, g4 = st["sr"], st["n"], st["skew"], st["kurt"]
    den = math.sqrt(max(1 - g3 * sr + (g4 - 1) / 4 * sr * sr, 1e-12))
    return float(norm.cdf((sr - sr0) * math.sqrt(n - 1) / den))


def max_drawdown(daily: pd.Series) -> float:
    eq = (1 + daily.fillna(0)).cumprod()
    return float((eq / eq.cummax() - 1).min())


# ── family R: weekly large-cap reversal ───────────────────────────────────────

def reversal(close: pd.DataFrame, volume: pd.DataFrame, rclose: pd.DataFrame, etf: set[str],
             start: str, end: str, cost_bps: float) -> dict[str, pd.Series]:
    days = close.index
    week = pd.Series(days, index=days).groupby(days.to_period("W-FRI")).last()
    trade_days = [d for d in week.values if pd.Timestamp(start) <= d <= pd.Timestamp(end)]
    stocks = [c for c in close.columns if c not in etf]
    c, v, rc = close[stocks], volume[stocks], rclose[stocks]
    dollar = (rc * v).rolling(20, min_periods=15).mean()
    vol20 = c.pct_change(fill_method=None).rolling(20, min_periods=15).std()
    cff = c.ffill(limit=5)                       # exit at the last trade if a name stops trading
    out: dict[str, list[float]] = {k: [] for k in ("R1-L", "R1-LS", "R2-L", "R2-LS")}
    prev_w: dict[str, pd.Series] = {k: pd.Series(dtype=float) for k in out}
    idx = []
    pos = {d: i for i, d in enumerate(days)}
    for t, t_next in zip(trade_days[:-1], trade_days[1:], strict=False):
        i = pos[t]
        if i < 26:
            continue
        sig_day = days[i - 1]
        elig = (rc.loc[sig_day] >= 5) & dollar.loc[sig_day].notna() & c.loc[sig_day].notna()
        uni = dollar.loc[sig_day][elig].nlargest(500).index
        r1 = (c.loc[sig_day, uni] / c.iloc[i - 6][uni] - 1).dropna()
        r2 = (r1 / vol20.loc[sig_day, r1.index]).replace([np.inf, -np.inf], np.nan).dropna()
        fwd = (cff.loc[t_next] / c.loc[t] - 1)
        idx.append(t_next)
        for name, sig in (("R1", r1), ("R2", r2)):
            sig = sig[fwd.reindex(sig.index).notna() & c.loc[t, sig.index].notna()]
            losers, winners = sig.nsmallest(50).index, sig.nlargest(50).index
            for book in ("L", "LS"):
                key = f"{name}-{book}"
                w = pd.Series(1 / len(losers), index=losers)
                if book == "LS":
                    w = pd.concat([w, pd.Series(-1 / len(winners), index=winners)])
                gross = float((w * fwd.reindex(w.index).fillna(0)).sum())
                turn = float(w.sub(prev_w[key], fill_value=0).abs().sum())
                out[key].append(gross - turn * cost_bps / 1e4)
                prev_w[key] = w
    return {k: pd.Series(vals, index=idx) for k, vals in out.items()}


def spy_weekly(close: pd.DataFrame, index: pd.Index) -> pd.Series:
    s = close["SPY"].reindex(index)
    return s.pct_change(fill_method=None)


def alpha_t(port: pd.Series, mkt: pd.Series) -> tuple[float, float]:
    df = pd.concat([port, mkt], axis=1).dropna()
    y, x = df.iloc[:, 0].values, df.iloc[:, 1].values
    xm = np.column_stack([np.ones_like(x), x])
    beta, *_ = np.linalg.lstsq(xm, y, rcond=None)
    resid = y - xm @ beta
    s2 = resid @ resid / (len(y) - 2)
    se = math.sqrt(s2 * np.linalg.inv(xm.T @ xm)[0, 0])
    return float(beta[0]), float(beta[0] / se)


# ── family T: vol-targeted ETF trend ──────────────────────────────────────────

def trend(close: pd.DataFrame, start: str, end: str, cost_bps: float) -> dict[str, pd.Series]:
    px = close[[e for e in ETFS if e in close.columns]]
    ret = px.pct_change(fill_method=None)
    vol60 = ret.rolling(60, min_periods=50).std() * math.sqrt(252)
    sma200 = px.rolling(200, min_periods=200).mean()
    hist = px.notna().cumsum()
    days = px.index
    month_end = pd.Series(days, index=days).groupby(days.to_period("M")).last().values
    sel = [d for d in month_end if d <= pd.Timestamp(end)]
    pos = {d: i for i, d in enumerate(days)}
    weights: dict[str, dict[pd.Timestamp, pd.Series]] = {"T1": {}, "T2": {}, "BENCH": {}}
    for t in sel:
        i = pos[t]
        if i < 1:
            continue
        s = days[i - 1]
        avail = [e for e in px.columns if hist.loc[s, e] >= 252 and pd.notna(vol60.loc[s, e])]
        if not avail:
            continue
        n = len(avail)
        r252 = px.loc[s, avail] / px.iloc[max(i - 1 - 252, 0)][avail] - 1
        for key, longs in (("T1", r252[r252 > 0].index),
                           ("T2", [e for e in avail if px.loc[s, e] > sma200.loc[s, e]])):
            w = pd.Series({e: (0.10 / n) / vol60.loc[s, e] for e in longs}, dtype=float)
            if w.sum() > 1:
                w = w / w.sum()
            weights[key][t] = w
        weights["BENCH"][t] = pd.Series(1 / n, index=avail)
    out = {}
    window = days[(days >= pd.Timestamp(start)) & (days <= pd.Timestamp(end))]
    for key, wmap in weights.items():
        daily = pd.Series(0.0, index=window)
        prev = pd.Series(dtype=float)
        rebal = sorted(wmap)
        for a, b in zip(rebal, rebal[1:] + [days[-1] + pd.Timedelta(days=1)], strict=False):
            w = wmap[a]
            span = window[(window > a) & (window <= b)] if b <= days[-1] else window[window > a]
            if len(span):
                daily.loc[span] = (ret.loc[span, w.index].fillna(0) * w).sum(axis=1)
            if a in daily.index:
                daily.loc[a] -= float(w.sub(prev, fill_value=0).abs().sum()) * cost_bps / 1e4
            prev = w
        out[key] = daily
    return out


# ── run ───────────────────────────────────────────────────────────────────────

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("window", choices=list(WINDOWS))
    ap.add_argument("--out", default="backtest_runs/daily_families")
    a = ap.parse_args()
    start, end = WINDOWS[a.window]
    close, volume, rclose, etf = load(end)
    last = close.index.max()
    if last < pd.Timestamp(end) - pd.Timedelta(days=7):
        print(f"data ends {last.date()}, before the window end {end}: refusing", file=sys.stderr)
        return 2
    res: dict[str, dict] = {"window": a.window, "start": start, "end": end,
                            "data_last_date": str(last.date()), "R": {}, "T": {}}
    rev = {cb: reversal(close, volume, rclose, etf, start, end, cb) for cb in (15.0, 25.0)}
    mkt = spy_weekly(close, rev[15.0]["R1-L"].index.insert(0, close.index[0]))
    srs_r = []
    for k in rev[15.0]:
        base, stress = sharpe_stats(rev[15.0][k], 52), sharpe_stats(rev[25.0][k], 52)
        row = {"base_15bps": base, "stress_25bps": stress}
        if k.endswith("-L"):
            al, at = alpha_t(rev[15.0][k], mkt.reindex(rev[15.0][k].index))
            row["spy_alpha_weekly"], row["spy_alpha_t"] = al, at
        res["R"][k] = row
        srs_r.append(base["sharpe_ann"])
    tr = {cb: trend(close, start, end, cb) for cb in (5.0, 10.0)}
    srs_t = []
    for k in tr[5.0]:
        res["T"][k] = {f"{lbl}": {**sharpe_stats(tr[cb][k], 252), "max_dd": max_drawdown(tr[cb][k]),
                                  "cagr": float((1 + tr[cb][k]).prod() ** (252 / len(tr[cb][k])) - 1)}
                       for lbl, cb in (("base_5bps", 5.0), ("stress_10bps", 10.0))}
        if k != "BENCH":
            srs_t.append(res["T"][k]["base_5bps"]["sharpe_ann"])
    ann = srs_r + srs_t
    var_ann = float(np.var(ann, ddof=1)) if len(ann) > 1 else 0.0
    for row in res["R"].values():
        row["dsr"] = deflated_sharpe(row["base_15bps"], var_ann / 52)
    for k in ("T1", "T2"):
        res["T"][k]["dsr"] = deflated_sharpe(res["T"][k]["base_5bps"], var_ann / 252)
    out = Path(a.out) / a.window
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(json.dumps(res, indent=2, default=float))
    for fam, series in (("R", rev[15.0]), ("T", tr[5.0])):
        pd.DataFrame(series).to_csv(out / f"{fam}_returns_base.csv")
    print(json.dumps(res, indent=1, default=lambda x: round(float(x), 4)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
