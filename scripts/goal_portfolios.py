"""Pre-registered goal portfolios (alt-data PR-2026-12-21-goal-portfolios.md).

    BACKTEST_DATA_DIR=... python scripts/goal_portfolios.py fetch-dividends   # Alpaca corporate actions
    BACKTEST_DATA_DIR=... python scripts/goal_portfolios.py dev | holdout

Total returns = split-adjusted closes + cash dividends (yield measured against the unadjusted
close before the ex-date, so splits cannot distort it). Research only.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import time
from pathlib import Path

import httpx
import pandas as pd

DATA = Path(os.environ.get("BACKTEST_DATA_DIR", "backtest_data"))
OUT = Path.home() / ".altoguarda/research/goal_portfolios"
SYMS = ["SPY", "IEF", "BIL", "EFA", "AGG"]
WINDOWS = {"dev": ("2016-01-04", "2023-12-29"), "holdout": ("2024-01-02", "2026-12-18")}
COST = 5 / 1e4


def fetch_dividends() -> None:
    h = {"APCA-API-KEY-ID": os.environ["ALPACA_KEY_ID"], "APCA-API-SECRET-KEY": os.environ["ALPACA_SECRET_KEY"]}
    rows = []
    for y in range(2015, 2027):
        tok = None
        while True:
            p: dict[str, str | int] = {"symbols": ",".join(SYMS), "types": "cash_dividend",
                                       "start": f"{y}-01-01", "end": f"{y}-12-31", "limit": 1000}
            if tok:
                p["page_token"] = tok
            r = httpx.get("https://data.alpaca.markets/v1/corporate-actions", headers=h, params=p, timeout=30)
            r.raise_for_status()
            b = r.json()
            rows += b.get("corporate_actions", {}).get("cash_dividends", [])
            tok = b.get("next_page_token")
            time.sleep(0.3)
            if not tok:
                break
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "dividends.json").write_text(json.dumps(rows))
    print(len(rows), "dividends")


def total_returns() -> pd.DataFrame:
    years = [y for y in range(2015, 2027) if (DATA / "daily" / f"{y}.parquet").exists()]
    adj = pd.concat([pd.read_parquet(DATA / "daily" / f"{y}.parquet", columns=["symbol", "date", "close"]) for y in years])
    raw = pd.concat([pd.read_parquet(DATA / "daily_raw" / f"{y}.parquet") for y in years])
    for x in (adj, raw):
        x["date"] = pd.to_datetime(x["date"]).dt.tz_localize(None).dt.normalize()
    adj = adj[adj.symbol.isin(SYMS)].drop_duplicates(["symbol", "date"]).pivot(index="date", columns="symbol", values="close").astype(float)
    raw = raw[raw.symbol.isin(SYMS)].drop_duplicates(["symbol", "date"]).pivot(index="date", columns="symbol", values="close").astype(float).reindex_like(adj)
    div = pd.DataFrame(json.loads((OUT / "dividends.json").read_text())).drop_duplicates(["symbol", "ex_date", "rate"])
    dy = pd.DataFrame(0.0, index=adj.index, columns=adj.columns)
    for _, r in div.iterrows():
        i = adj.index.searchsorted(pd.Timestamp(r.ex_date))
        if 0 < i < len(adj.index) and r.symbol in adj.columns:
            prev = raw[r.symbol].iloc[i - 1]
            if pd.notna(prev) and prev > 0:
                dy.iloc[i, adj.columns.get_loc(r.symbol)] += float(r.rate) / prev
    return (adj.pct_change(fill_method=None).fillna(0) + dy).where(adj.notna()), adj


def weights(adj: pd.DataFrame, tr: pd.DataFrame) -> dict[str, dict[pd.Timestamp, dict[str, float]]]:
    sma = adj.rolling(200, min_periods=200).mean()
    tri = (1 + tr.fillna(0)).cumprod()
    days = adj.index
    month_last = pd.Series(days, index=days).groupby(days.to_period("M")).last().values
    out: dict[str, dict[pd.Timestamp, dict[str, float]]] = {k: {} for k in ("D1", "D2", "D3", "B_6040", "B_SPY", "B_BIL")}
    pos = {d: i for i, d in enumerate(days)}
    for t in month_last:
        i = pos[t]
        if i < 253:
            continue
        s = days[i - 1]
        def up(x: str, s: pd.Timestamp = s) -> bool:
            return bool(adj.loc[s, x] > sma.loc[s, x])
        out["D1"][t] = {"SPY": 1.0} if up("SPY") else {"BIL": 1.0}
        w: dict[str, float] = {}
        for sym, wt in (("SPY", 0.6), ("IEF", 0.4)):
            k = sym if up(sym) else "BIL"
            w[k] = w.get(k, 0) + wt
        out["D2"][t] = w
        r12 = {x: tri.loc[s, x] / tri.iloc[i - 1 - 252][x] - 1 for x in ("SPY", "EFA", "BIL")}
        out["D3"][t] = ({"SPY": 1.0} if r12["SPY"] >= r12["EFA"] else {"EFA": 1.0}) if r12["SPY"] > r12["BIL"] else {"AGG": 1.0}
        out["B_6040"][t] = {"SPY": 0.6, "IEF": 0.4}
        out["B_SPY"][t] = {"SPY": 1.0}
        out["B_BIL"][t] = {"BIL": 1.0}
    return out


def run_window(tr: pd.DataFrame, wmap: dict[pd.Timestamp, dict[str, float]], start: str, end: str) -> pd.Series:
    days = tr.index[(tr.index >= pd.Timestamp(start)) & (tr.index <= pd.Timestamp(end))]
    rebal = sorted(wmap)
    daily = pd.Series(0.0, index=days)
    prev: dict[str, float] = {}
    for k, a in enumerate(rebal):
        b = rebal[k + 1] if k + 1 < len(rebal) else tr.index[-1] + pd.Timedelta(days=1)
        w = wmap[a]
        span = days[(days > a) & (days <= b)]
        if len(span):
            daily.loc[span] = sum(tr.loc[span, x].fillna(0) * wt for x, wt in w.items())
        if a in daily.index:
            turn = sum(abs(w.get(x, 0) - prev.get(x, 0)) for x in set(w) | set(prev))
            daily.loc[a] -= turn * COST
        prev = w
    return daily


def stats(d: pd.Series) -> dict[str, float]:
    eq = (1 + d).cumprod()
    years = len(d) / 252
    return {"cagr_pct": float((eq.iloc[-1] ** (1 / years) - 1) * 100), "max_dd_pct": float((eq / eq.cummax() - 1).min() * 100),
            "sharpe": float(d.mean() / d.std() * math.sqrt(252)) if d.std() > 0 else float("nan"),
            "worst_month_pct": float(((1 + d).groupby(d.index.to_period("M")).prod() - 1).min() * 100),
            "pct_months_negative": float((((1 + d).groupby(d.index.to_period("M")).prod() - 1) < 0).mean() * 100)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["fetch-dividends", *WINDOWS])
    a = ap.parse_args()
    if a.cmd == "fetch-dividends":
        fetch_dividends()
        return 0
    start, end = WINDOWS[a.cmd]
    tr, adj = total_returns()
    wm = weights(adj, tr)
    res = {k: stats(run_window(tr, w, start, end)) for k, w in wm.items()}
    floor = res["B_BIL"]["cagr_pct"] + 3.0
    for k in ("D1", "D2", "D3"):
        res[k]["pass"] = bool(res[k]["cagr_pct"] >= floor and res[k]["max_dd_pct"] >= -15.0)
    res["_rule"] = {"cagr_floor_pct": floor, "max_dd_limit_pct": -15.0}
    (OUT / a.cmd).mkdir(parents=True, exist_ok=True)
    (OUT / a.cmd / "results.json").write_text(json.dumps(res, indent=2))
    for k, v in res.items():
        print(k, {kk: (round(vv, 2) if isinstance(vv, float) else vv) for kk, vv in v.items()})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
