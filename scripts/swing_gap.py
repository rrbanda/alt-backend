"""Pre-registered multi-day "gap and go" swing test (daily bars).

Implements alt-data docs/preregistrations/PR-2026-12-21-swing-gap-and-go.md exactly.

    BACKTEST_DATA_DIR=... python scripts/swing_gap.py dev
    BACKTEST_DATA_DIR=... python scripts/swing_gap.py holdout

Research only: nothing in the trading path imports this.
"""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path

import numpy as np
import pandas as pd

DATA = Path(os.environ.get("BACKTEST_DATA_DIR", "backtest_data"))
WINDOWS = {"dev": ("2016-01-04", "2023-12-29"), "holdout": ("2024-01-02", "2026-12-18")}
VARIANTS = {"S1": 10, "S2": 20}
MAX_PER_DAY = 5


def load(end: str) -> tuple[pd.DataFrame, pd.Series]:
    years = range(2015, int(end[:4]) + 1)
    cols = ["symbol", "date", "open", "high", "low", "close", "volume"]
    df = pd.concat([pd.read_parquet(DATA / "daily" / f"{y}.parquet", columns=cols) for y in years if (DATA / "daily" / f"{y}.parquet").exists()])
    raw = pd.concat([pd.read_parquet(DATA / "daily_raw" / f"{y}.parquet") for y in years if (DATA / "daily" / f"{y}.parquet").exists()])
    for x in (df, raw):
        x["date"] = pd.to_datetime(x["date"]).dt.tz_localize(None).dt.normalize()
    df = df[df.date <= end].drop_duplicates(["symbol", "date"])
    raw = raw[raw.date <= end].drop_duplicates(["symbol", "date"]).rename(columns={"close": "raw_close"})
    df = df.merge(raw[["symbol", "date", "raw_close"]], on=["symbol", "date"], how="left")
    for c in ("open", "high", "low", "close", "volume", "raw_close"):
        df[c] = df[c].astype(float)
    spy = df[df.symbol == "SPY"].set_index("date").close.sort_index()
    assets = pd.read_parquet(DATA / "assets.parquet")
    etf = set(assets.loc[assets.is_etf.astype(bool), "symbol"])
    df = df[~df.symbol.isin(etf)].sort_values(["symbol", "date"]).reset_index(drop=True)
    return df, spy


def signals(df: pd.DataFrame) -> pd.DataFrame:
    g = df.groupby("symbol", sort=False)
    df["prev_close"] = g.close.shift(1)
    df["avgvol20"] = g.volume.transform(lambda v: v.shift(1).rolling(20, min_periods=20).mean())
    dv = df.raw_close * df.volume
    df["dollar20"] = dv.groupby(df.symbol, sort=False).transform(
        lambda v: v.shift(1).rolling(20, min_periods=20).mean())
    rng = (df.high - df.low).replace(0, np.nan)
    df["vol_ratio"] = df.volume / df.avgvol20
    sig = ((df.open / df.prev_close - 1 >= 0.04) & (df.vol_ratio >= 3) & (df.close >= df.open)
           & ((df.close - df.low) >= 0.5 * rng) & (df.raw_close >= 5) & (df.dollar20 >= 20e6))
    df["signal"] = sig.fillna(False)
    return df


def simulate(df: pd.DataFrame, spy: pd.Series, start: str, end: str, hold: int,
             cost_bps: float) -> pd.DataFrame:
    c = cost_bps / 1e4
    s0, s1 = pd.Timestamp(start), pd.Timestamp(end)
    cand = df[df.signal & (df.date >= s0) & (df.date <= s1)]
    cand = cand.sort_values(["date", "vol_ratio"], ascending=[True, False])
    cand = cand.groupby("date", sort=True).head(MAX_PER_DAY)
    bysym = {s: g.reset_index(drop=True) for s, g in df.groupby("symbol", sort=False)}
    busy_until: dict[str, pd.Timestamp] = {}
    rows = []
    for _, r in cand.iterrows():
        sym = r.symbol
        if sym in busy_until and r.date <= busy_until[sym]:
            continue
        g = bysym[sym]
        i = int(np.searchsorted(g.date.values, np.datetime64(r.date)))
        if i + 1 >= len(g):
            continue
        entry, stop = float(g.open[i + 1]), float(r.low)
        if not entry > stop:
            continue
        exit_px, exit_i, reason = None, None, "TIME"
        last = min(i + hold, len(g) - 1)
        for j in range(i + 1, last + 1):
            if g.low[j] <= stop:
                exit_px, exit_i, reason = min(float(g.open[j]), stop), j, "STOP"
                break
        if exit_px is None:
            exit_i = last
            exit_px = float(g.close[last])
            reason = "TIME" if last == i + hold else "DATA_END"
        net_ret = (exit_px * (1 - c) - entry * (1 + c)) / entry
        risk_frac = (entry - stop) / entry
        d_entry, d_exit = g.date[i + 1], g.date[exit_i]
        sp = spy.reindex([r.date, d_exit]).values
        spy_ret = float(sp[1] / sp[0] - 1) if np.all(np.isfinite(sp)) else float("nan")
        rows.append({"symbol": sym, "signal_date": r.date, "entry_date": d_entry, "exit_date": d_exit,
                     "entry": entry, "stop": stop, "exit": exit_px, "reason": reason,
                     "R": net_ret / risk_frac, "R_mkt": (net_ret - spy_ret) / risk_frac,
                     "risk_pct": risk_frac * 100, "vol_ratio": float(r.vol_ratio)})
        busy_until[sym] = d_exit
    return pd.DataFrame(rows)


def tstat(t: pd.DataFrame, col: str) -> float:
    daily = t.groupby("entry_date")[col].sum()
    return float(daily.mean() / daily.std() * math.sqrt(len(daily))) if len(daily) > 2 else float("nan")


def summary(t: pd.DataFrame) -> dict:
    if t.empty:
        return {"n": 0}
    yrs = t.groupby(t.entry_date.dt.year).R.mean()
    return {"n": len(t), "R": float(t.R.mean()), "t": tstat(t, "R"), "R_mkt": float(t.R_mkt.mean()),
            "t_mkt": tstat(t, "R_mkt"), "hit": float((t.R > 0).mean()),
            "median_risk_pct": float(t.risk_pct.median()), "stop_share": float((t.reason == "STOP").mean()),
            "trades_per_year": float(len(t) / max(t.entry_date.dt.year.nunique(), 1)),
            "R_by_year": {int(k): float(v) for k, v in yrs.items()}}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("window", choices=list(WINDOWS))
    ap.add_argument("--out", default=str(Path.home() / ".altoguarda/research/swing_gap"))
    a = ap.parse_args()
    start, end = WINDOWS[a.window]
    df, spy = load(end)
    df = signals(df)
    out = Path(a.out) / a.window
    out.mkdir(parents=True, exist_ok=True)
    res: dict = {"window": a.window, "start": start, "end": end, "variants": {}}
    for name, hold in VARIANTS.items():
        res["variants"][name] = {}
        for lbl, cb in (("base_15bps", 15.0), ("stress_25bps", 25.0)):
            t = simulate(df, spy, start, end, hold, cb)
            t.to_csv(out / f"{name}_{lbl}_trades.csv", index=False)
            res["variants"][name][lbl] = summary(t)
    (out / "results.json").write_text(json.dumps(res, indent=2, default=float))
    print(json.dumps(res, indent=1, default=lambda x: round(float(x), 4)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
