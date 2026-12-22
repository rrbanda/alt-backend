"""Replay ORB fills against the consolidated (SIP) tape and NBBO quotes.

Implements alt-data docs/preregistrations/PR-2026-12-21-quote-replay-news-orb.md.

    python scripts/quote_replay.py run        # fetch ticks/quotes, replay, write replay.csv
    python scripts/quote_replay.py evaluate   # apply the pass rule, print the summary

Needs ALPACA_KEY_ID / ALPACA_SECRET_KEY (historical SIP ticks are free beyond 15 minutes).
Input: ~/.altoguarda/research/news_test/trades_with_news.csv. Research only.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import time
from datetime import date
from pathlib import Path

import httpx
import pandas as pd

DIR = Path(os.environ.get("NEWS_TEST_DIR", Path.home() / ".altoguarda/research/news_test"))
BASE = "https://data.alpaca.markets/v2/stocks"
REACTION = pd.Timedelta(milliseconds=200)
EXCLUDE = {"T", "U", "Z"}          # extended hours, out-of-sequence
HALF = date(2026, 9, 1)
SEED = 20261221


class Tape:
    def __init__(self) -> None:
        self.h = {"APCA-API-KEY-ID": os.environ["ALPACA_KEY_ID"],
                  "APCA-API-SECRET-KEY": os.environ["ALPACA_SECRET_KEY"]}
        self.c = httpx.Client(timeout=30)
        self.requests = 0

    def _get(self, sym: str, kind: str, start: pd.Timestamp, end: pd.Timestamp,
             max_pages: int = 5, sort: str = "asc") -> list[dict]:
        out: list[dict] = []
        params: dict[str, str | int] = {"start": start.isoformat(), "end": end.isoformat(),
                                        "limit": 10000 if sort == "asc" else 50, "feed": "sip",
                                        "sort": sort}
        for _ in range(max_pages):
            r = self.c.get(f"{BASE}/{sym}/{kind}", headers=self.h, params=params)
            self.requests += 1
            if r.status_code == 429:
                time.sleep(5)
                continue
            r.raise_for_status()
            body = r.json()
            out.extend(body.get(kind) or [])
            time.sleep(0.31)
            tok = body.get("next_page_token")
            if not tok:
                break
            params["page_token"] = tok
        return out

    def first_cross(self, sym: str, bar: pd.Timestamp, level: float, up: bool) -> pd.Timestamp | None:
        for span in (60, 120):
            ticks = self._get(sym, "trades", bar, bar + pd.Timedelta(seconds=span))
            for tk in ticks:
                if set(tk.get("c") or []) & EXCLUDE:
                    continue
                p = float(tk["p"])
                if (p >= level) if up else (p <= level):
                    return pd.Timestamp(tk["t"])
        return None

    def quote_at(self, sym: str, t: pd.Timestamp) -> tuple[float, float] | None:
        """The NBBO in force at t: the latest valid quote at or before t (last 60 s)."""
        qs = self._get(sym, "quotes", t - pd.Timedelta(seconds=60), t, max_pages=1, sort="desc")
        for q in qs:
            bid, ask = float(q.get("bp") or 0), float(q.get("ap") or 0)
            if bid > 0 and ask >= bid:
                return bid, ask
        return None


def sample() -> pd.DataFrame:
    t = pd.read_csv(DIR / "trades_with_news.csv")
    fresh = t[t.fresh_news].assign(group="fresh_news")
    ctrl = t[~t.fresh_news & ~t.overnight_news].sample(n=300, random_state=SEED).assign(group="control")
    return pd.concat([fresh, ctrl], ignore_index=True)


def replay_one(tape: Tape, r: pd.Series) -> dict:
    long = r.side == "long"
    sym = r.symbol
    trig = float(r.or_high if long else r.or_low)
    bar = pd.Timestamp(r.entry_time)
    t_in = tape.first_cross(sym, bar, trig, up=long)
    if t_in is None:
        return {"status": "no_entry_cross"}
    q = tape.quote_at(sym, t_in + REACTION)
    if q is None:
        return {"status": "no_entry_quote"}
    bid, ask = q
    fill_in = ask if long else bid
    spread_bps = (ask - bid) / ((ask + bid) / 2) * 1e4
    if r.exit_reason == "STOP":
        t_out = tape.first_cross(sym, pd.Timestamp(r.exit_time), float(r.stop_initial), up=not long)
        if t_out is None:
            return {"status": "no_stop_cross"}
        q2 = tape.quote_at(sym, t_out + REACTION)
    else:
        q2 = tape.quote_at(sym, pd.Timestamp(r.exit_time) + REACTION)
    if q2 is None:
        return {"status": "no_exit_quote"}
    fill_out = q2[0] if long else q2[1]
    sgn = 1 if long else -1
    extra = sgn * (fill_in - r.entry_price) + sgn * (r.exit_price - fill_out)
    risk = abs(r.entry_price - r.stop_initial) * r.qty
    return {"status": "ok", "fill_in": fill_in, "fill_out": fill_out, "entry_spread_bps": spread_bps,
            "entry_slip_bps": sgn * (fill_in - r.entry_price) / r.entry_price * 1e4,
            "exit_slip_bps": sgn * (r.exit_price - fill_out) / r.exit_price * 1e4,
            "R_backtest": r.net_pnl / risk, "R_replay": (r.net_pnl - extra * r.qty) / risk}


def run() -> None:
    s = sample()
    # identical entry events appear in both arms: replay each (date, symbol, side, entry, exit) once
    key = ["date", "symbol", "side", "entry_time", "entry_price", "exit_time", "exit_price",
           "exit_reason", "or_high", "or_low", "stop_initial"]
    tape = Tape()
    cache: dict[tuple, dict] = {}
    rows = []
    for i, r in s.iterrows():
        k = tuple(r[c] for c in key)
        if k not in cache:
            try:
                cache[k] = replay_one(tape, r)
            except httpx.HTTPError as exc:
                cache[k] = {"status": f"http_error:{type(exc).__name__}"}
        rows.append({**r.to_dict(), **cache[k]})
        if i % 50 == 0:
            print(f"{i}/{len(s)} replayed, {tape.requests} requests", flush=True)
    pd.DataFrame(rows).to_csv(DIR / "replay.csv", index=False)
    print(f"done: {len(rows)} trades, {len(cache)} unique events, {tape.requests} requests")


def _t(df: pd.DataFrame, col: str) -> tuple[float, float, int]:
    if df.empty:
        return float("nan"), float("nan"), 0
    daily = df.groupby("date")[col].sum()
    tt = daily.mean() / daily.std() * math.sqrt(len(daily)) if len(daily) > 2 else float("nan")
    return float(df[col].mean()), float(tt), len(df)


def evaluate() -> None:
    d = pd.read_csv(DIR / "replay.csv")
    d["d"] = pd.to_datetime(d.date).dt.date
    res: dict = {"status_counts": d.status.value_counts().to_dict(), "groups": {}}
    ok = d[d.status == "ok"]
    for (grp, arm), g in ok.groupby(["group", "arm"]):
        r, tt, n = _t(g, "R_replay")
        res["groups"][f"{grp}/{arm}"] = {
            "n": n, "R_backtest": float(g.R_backtest.mean()), "R_replay": r, "t": tt,
            "R_replay_first_half": _t(g[g.d < HALF], "R_replay")[0],
            "R_replay_second_half": _t(g[g.d >= HALF], "R_replay")[0],
            "entry_spread_bps_median": float(g.entry_spread_bps.median()),
            "entry_slip_bps_median": float(g.entry_slip_bps.median()),
            "entry_slip_bps_mean": float(g.entry_slip_bps.mean()),
            "exit_slip_bps_median": float(g.exit_slip_bps.median()),
            "pass": bool(grp == "fresh_news" and r > 0 and tt >= 2.0
                         and _t(g[g.d < HALF], "R_replay")[0] > 0
                         and _t(g[g.d >= HALF], "R_replay")[0] > 0)}
    (DIR / "replay_results.json").write_text(json.dumps(res, indent=2, default=float))
    print(json.dumps(res, indent=1, default=lambda x: round(float(x), 3)))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("run", "evaluate"))
    run() if ap.parse_args().cmd == "run" else evaluate()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
