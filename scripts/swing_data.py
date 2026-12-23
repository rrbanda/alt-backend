#!/usr/bin/env python3
"""Data for the ALT-SWING-01 trial (alt-data PR-2026-12-23-swing-relative-strength).

    . <alpaca env>   # ALPACA_KEY_ID / ALPACA_SECRET_KEY (market data only)
    python scripts/swing_data.py fetch-actions      # mergers + renames 2016..2026 (cached JSONL)
    python scripts/swing_data.py build-supplement   # delisting records → supplement.json
    python scripts/swing_data.py fetch-bars         # daily bars (split-adjusted + raw) for them
    python scripts/swing_data.py fetch-dividends    # SPY / RSP / BIL cash dividends
    python scripts/swing_data.py fetch-stock-dividends  # every panel stock (panel_symbols.json)

Inputs:
- ``SWING_BASE_DATA`` (default ``~/.altoguarda/research/holdout_data``): dataset
  ``daily-sip-2015-2026``.
- ``ALT_DATA_DIR`` (default ``~/workspace/alt-data``): the v3 supplement reference.

Outputs go to ``SWING_DATA_DIR`` (default ``~/.altoguarda/research/swing_v4``). The base
dataset is never modified.

Network goes only to data.alpaca.markets, through ``backtest.alpaca_data.market_data_client``,
which refuses any trading host. Each step is idempotent: re-running it overwrites its own
output.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backtest.alpaca_data import AlpacaClient, market_data_client  # noqa: E402
from backtest.download import get_bars_resilient, requestable_symbols  # noqa: E402
from backtest.swing.supplement import (  # noqa: E402
    Delisting,
    from_reference,
    merge,
    parse_corporate_actions,
)

logger = logging.getLogger("swing_data")

BASE = Path(os.environ.get("SWING_BASE_DATA", "~/.altoguarda/research/holdout_data")).expanduser()
OUT = Path(os.environ.get("SWING_DATA_DIR", "~/.altoguarda/research/swing_v4")).expanduser()
ALT_DATA = Path(os.environ.get("ALT_DATA_DIR", "~/workspace/alt-data")).expanduser()
V3_REFERENCE = ALT_DATA / "reference" / "delisted-supplement-2016-2023.yaml"

DATA_START = date(2015, 10, 1)
DATA_END = date(2026, 12, 18)
ACTION_TYPES = "cash_merger,stock_merger,stock_and_cash_merger,name_change"
BENCHMARKS = ("SPY", "RSP", "BIL", "IEF", "IVV")
BARS_BATCH = 100


def _months(start: date, end: date) -> list[tuple[date, date]]:
    out, cur = [], start.replace(day=1)
    while cur <= end:
        nxt = (cur.replace(day=28) + timedelta(days=4)).replace(day=1)
        out.append((cur, min(nxt - timedelta(days=1), end)))
        cur = nxt
    return out


def _paged(client: AlpacaClient, params: dict[str, Any]) -> list[dict[str, Any]]:
    pages: list[dict[str, Any]] = []
    token: str | None = None
    while True:
        p = {**params, **({"page_token": token} if token else {})}
        body = client.get_corporate_actions(p)
        pages.append(body)
        token = body.get("next_page_token")
        if not token:
            return pages


def fetch_actions(client: AlpacaClient) -> None:
    path = OUT / "corporate_actions.jsonl"
    n = 0
    with path.open("w") as fh:
        for start, end in _months(date(2016, 1, 1), DATA_END):
            for page in _paged(client, {"types": ACTION_TYPES, "start": start.isoformat(),
                                        "end": end.isoformat(), "limit": 1000}):
                fh.write(json.dumps(page) + "\n")
                n += sum(len(v) for v in (page.get("corporate_actions") or {}).values())
    logger.info("fetch-actions: %d actions → %s", n, path)


def build_supplement() -> None:
    known = set(pd.read_parquet(BASE / "assets.parquet", columns=["symbol"])["symbol"])
    records: list[Delisting] = from_reference(yaml.safe_load(V3_REFERENCE.read_text()))
    with (OUT / "corporate_actions.jsonl").open() as fh:
        for line in fh:
            records += parse_corporate_actions(json.loads(line))
    merged = merge(r for r in records if r.last_date >= DATA_START)
    rows = [{"symbol": d.symbol, "last_date": d.last_date.isoformat(), "kind": d.kind,
             "successor": d.successor, "in_asset_list": d.symbol in known}
            for d in merged.values()]
    (OUT / "supplement.json").write_text(json.dumps(rows, indent=1))
    absent = sum(not r["in_asset_list"] for r in rows)
    logger.info("build-supplement: %d tickers (%d absent from the asset list, %d reused)",
                len(rows), absent, len(rows) - absent)


def _bars_frame(bars: dict[str, list[dict[str, Any]]], cutoff: dict[str, str]) -> pd.DataFrame:
    rows = [
        {"symbol": sym, "date": b["t"][:10], "open": b["o"], "high": b["h"], "low": b["l"],
         "close": b["c"], "volume": int(b["v"])}
        for sym, lst in bars.items() for b in lst
    ]
    df = pd.DataFrame(rows, columns=["symbol", "date", "open", "high", "low", "close", "volume"])
    return df[df["date"] <= df["symbol"].map(cutoff)].reset_index(drop=True)


def fetch_bars(client: AlpacaClient) -> None:
    rows = json.loads((OUT / "supplement.json").read_text())
    cutoff = {r["symbol"]: min(r["last_date"], DATA_END.isoformat())
              for r in rows if not r["in_asset_list"]}
    symbols = requestable_symbols(sorted(cutoff))
    for adjustment, name in (("split", "supplement_daily.parquet"),
                             ("raw", "supplement_daily_raw.parquet")):
        frames = []
        for i in range(0, len(symbols), BARS_BATCH):
            batch = symbols[i:i + BARS_BATCH]
            bars = get_bars_resilient(client, batch, start=DATA_START.isoformat(),
                                      end=DATA_END.isoformat(), adjustment=adjustment)
            frames.append(_bars_frame(bars, cutoff))
            logger.info("fetch-bars %s: %d/%d symbols", adjustment, i + len(batch), len(symbols))
        df = pd.concat(frames, ignore_index=True)
        df.to_parquet(OUT / name, index=False)
        logger.info("fetch-bars %s: %d rows, %d symbols with bars", adjustment, len(df),
                    df["symbol"].nunique())


def fetch_dividends(client: AlpacaClient) -> None:
    out: list[dict[str, Any]] = []
    for year in range(DATA_START.year, DATA_END.year + 1):
        for page in _paged(client, {"symbols": ",".join(BENCHMARKS), "types": "cash_dividend",
                                    "start": f"{year}-01-01", "end": f"{year}-12-31",
                                    "limit": 1000}):
            out += (page.get("corporate_actions") or {}).get("cash_dividends") or []
    df = pd.DataFrame(out)[["symbol", "ex_date", "rate"]].drop_duplicates()
    df.to_parquet(OUT / "dividends.parquet", index=False)
    logger.info("fetch-dividends: %s", df.groupby("symbol").size().to_dict())


def fetch_stock_dividends(client: AlpacaClient) -> None:
    """Cash dividends of every stock in the panel (written by scripts/swing_trial.py panel)."""
    tickers = sorted({s.partition("~")[0] for s in
                      json.loads((OUT / "panel_symbols.json").read_text())})
    out: list[dict[str, Any]] = []
    for i in range(0, len(tickers), BARS_BATCH):
        batch = ",".join(tickers[i:i + BARS_BATCH])
        for year in range(DATA_START.year, DATA_END.year + 1):
            for page in _paged(client, {"symbols": batch, "types": "cash_dividend",
                                        "start": f"{year}-01-01", "end": f"{year}-12-31",
                                        "limit": 1000}):
                out += (page.get("corporate_actions") or {}).get("cash_dividends") or []
        logger.info("fetch-stock-dividends: %d/%d tickers", min(i + BARS_BATCH, len(tickers)),
                    len(tickers))
    df = pd.DataFrame(out)[["symbol", "ex_date", "rate"]].drop_duplicates()
    df.to_parquet(OUT / "stock_dividends.parquet", index=False)
    logger.info("fetch-stock-dividends: %d dividends for %d tickers", len(df), df["symbol"].nunique())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=["fetch-actions", "build-supplement", "fetch-bars",
                                         "fetch-dividends", "fetch-stock-dividends"])
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    OUT.mkdir(parents=True, exist_ok=True)
    if args.step == "build-supplement":
        build_supplement()
        return 0
    with market_data_client() as client:
        {"fetch-actions": fetch_actions, "fetch-bars": fetch_bars,
         "fetch-dividends": fetch_dividends,
         "fetch-stock-dividends": fetch_stock_dividends}[args.step](client)
    return 0


if __name__ == "__main__":
    sys.exit(main())
