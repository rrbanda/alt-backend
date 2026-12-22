"""Pre-registered news-catalyst ORB test (alt-data PR-2026-12-21-news-catalyst-orb.md).

    python scripts/news_orb_test.py fetch     # Alpaca news for the traded symbols -> news.jsonl
    python scripts/news_orb_test.py evaluate  # join to the fixed ORB trade lists, apply the rules

Needs ALPACA_KEY_ID / ALPACA_SECRET_KEY (market data). ORB trades come from the holdout run
(ORB_HOLDOUT_DIR, default ~/.altoguarda/research/orb_holdout). Research only.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pandas as pd

ET = ZoneInfo("America/New_York")
HOLDOUT = Path(os.environ.get("ORB_HOLDOUT_DIR", Path.home() / ".altoguarda/research/orb_holdout"))
OUT = Path(os.environ.get("NEWS_TEST_DIR", Path.home() / ".altoguarda/research/news_test"))
START, END = date(2026, 4, 29), date(2026, 12, 18)
HALF = date(2026, 9, 1)
ARMS = ("C0_B0_shorts", "P0_paper")
COST_BPS = 10.0
FRESH_MIN = 15


def trades() -> pd.DataFrame:
    frames = []
    for arm in ARMS:
        t = pd.read_csv(HOLDOUT / arm / "2026" / "trades.csv")
        t["arm"] = arm
        frames.append(t)
    t = pd.concat(frames, ignore_index=True)
    t["d"] = pd.to_datetime(t.date).dt.date
    return t[(t.d >= START) & (t.d <= END)].copy()


def fetch() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    h = {"APCA-API-KEY-ID": os.environ["ALPACA_KEY_ID"],
         "APCA-API-SECRET-KEY": os.environ["ALPACA_SECRET_KEY"]}
    t = trades()
    days = sorted(t.d.unique())
    sessions = sorted(set(days))
    out = OUT / "news.jsonl"
    seen: set[str] = set()
    n_req = 0
    with out.open("w") as f, httpx.Client(timeout=30) as c:
        for i, d in enumerate(sessions):
            syms = sorted(t.loc[t.d == d, "symbol"].unique())
            prev = d - timedelta(days=1)
            while prev.weekday() >= 5:
                prev -= timedelta(days=1)
            start = datetime(prev.year, prev.month, prev.day, 16, 0, tzinfo=ET)
            end = datetime(d.year, d.month, d.day, 16, 0, tzinfo=ET)
            for k in range(0, len(syms), 40):
                params: dict[str, str | int] = {
                    "symbols": ",".join(syms[k:k + 40]), "start": start.isoformat(),
                    "end": end.isoformat(), "limit": 50, "sort": "asc"}
                token = None
                while True:
                    if token:
                        params["page_token"] = token
                    r = c.get("https://data.alpaca.markets/v1beta1/news", headers=h, params=params)
                    n_req += 1
                    if r.status_code == 429:
                        time.sleep(5)
                        continue
                    r.raise_for_status()
                    body = r.json()
                    for a in body.get("news", []):
                        if str(a["id"]) not in seen:
                            seen.add(str(a["id"]))
                            f.write(json.dumps({"id": a["id"], "created_at": a["created_at"],
                                                "symbols": a["symbols"], "source": a["source"],
                                                "headline": a["headline"]}) + "\n")
                    token = body.get("next_page_token")
                    time.sleep(0.31)            # stay under 200 requests/min
                    if not token:
                        break
            if i % 20 == 0:
                print(f"{d}: {len(seen)} articles, {n_req} requests", flush=True)
    print(f"done: {len(seen)} articles, {n_req} requests -> {out}")


def _tday(t: pd.DataFrame) -> tuple[float, float, int]:
    if t.empty:
        return float("nan"), float("nan"), 0
    daily = t.groupby("d").R_real.sum()
    tt = daily.mean() / daily.std() * math.sqrt(len(daily)) if len(daily) > 2 else float("nan")
    return float(t.R_real.mean()), float(tt), len(t)


def evaluate() -> None:
    t = trades()
    news = pd.read_json(OUT / "news.jsonl", lines=True)
    news["ts"] = pd.to_datetime(news.created_at, utc=True)
    rows = news.explode("symbols").rename(columns={"symbols": "symbol"})[["symbol", "ts"]]
    by_sym = {s: g.ts.sort_values().tolist() for s, g in rows.groupby("symbol")}
    entry = pd.to_datetime(t.entry_time, utc=True)
    on, fr = [], []
    for sym, d, ent in zip(t.symbol, t.d, entry, strict=True):
        prev = d - timedelta(days=1)
        while prev.weekday() >= 5:
            prev -= timedelta(days=1)
        a = pd.Timestamp(datetime(prev.year, prev.month, prev.day, 16, 0, tzinfo=ET))
        o = pd.Timestamp(datetime(d.year, d.month, d.day, 9, 30, tzinfo=ET))
        ts = by_sym.get(sym, [])
        on.append(any(a < x < o for x in ts))
        fr.append(any(max(o, ent - pd.Timedelta(minutes=FRESH_MIN)) <= x <= ent for x in ts))
    t["overnight_news"], t["fresh_news"] = on, fr
    risk = (t.entry_price - t.stop_initial).abs() * t.qty
    t = t[risk > 0].copy()
    risk = risk[risk > 0]
    extra = COST_BPS / 1e4 * (t.entry_price + t.exit_price) * t.qty
    t["R_base"] = t.net_pnl / risk
    t["R_real"] = (t.net_pnl - extra) / risk
    result: dict[str, dict] = {"window": f"{START}..{END}", "articles": int(len(news)),
                               "sources": news.source.value_counts().to_dict(), "tests": {}}
    for arm in ARMS:
        a = t[t.arm == arm]
        result["tests"][f"{arm}/all"] = dict(zip(("R_real", "t", "n"), _tday(a), strict=True))
        for feat in ("overnight_news", "fresh_news"):
            sub, comp = a[a[feat]], a[~a[feat]]
            r, tt, n = _tday(sub)
            rc, tc, nc = _tday(comp)
            h1 = _tday(sub[sub.d < HALF])[0]
            h2 = _tday(sub[sub.d >= HALF])[0]
            passed = (r > 0 and tt >= 2.5 and h1 > 0 and h2 > 0 and r > rc)
            result["tests"][f"{arm}/{feat}"] = {
                "n": n, "R_real": r, "t": tt, "R_real_first_half": h1, "R_real_second_half": h2,
                "R_base": float(sub.R_base.mean()) if n else float("nan"),
                "complement_n": nc, "complement_R_real": rc, "complement_t": tc, "pass": bool(passed)}
    (OUT / "results.json").write_text(json.dumps(result, indent=2, default=float))
    t.to_csv(OUT / "trades_with_news.csv", index=False)
    print(json.dumps(result, indent=1, default=lambda x: round(float(x), 4)))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("fetch", "evaluate"))
    a = ap.parse_args()
    fetch() if a.cmd == "fetch" else evaluate()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
