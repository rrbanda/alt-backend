"""AR-001/006: dated SIP opening evidence for a reviewed filing cohort; GET only."""

import argparse
import json
import os
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal as D
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import httpx
import pandas as pd
import pandas_market_calendars as calendars

from app.research.sec_portfolio import Daily, terms
from app.services.strategy_execution_policy import ProtectedEntry, within_bounds
from scripts.sec_free_coverage import read_pages


def inspect(c, item, d, *, page_reader=read_pages):
    _, sym, exchange = item["originalReview"]["classes"][0]
    start = pd.Timestamp(item["sessionOpen"])
    prior = (
        calendars.get_calendar("NYSE")
        .schedule(
            start_date=start.date() - timedelta(days=110), end_date=start.date() - timedelta(days=1)
        )
        .tail(61)
    )
    if len(prior) != 61:
        raise ValueError("WARMUP_CALENDAR")

    def fetch(kind, start_, end_, **extras):
        return page_reader(
            c,
            kind,
            sym,
            dict(
                asof=start.date().isoformat(),
                start=start_.isoformat(),
                end=end_.isoformat(),
                **extras,
            ),
            d,
        )

    bars, bh = fetch(
        "bars",
        prior.market_open.iloc[0].normalize(),
        prior.market_close.iloc[-1],
        timeframe="1Day",
        adjustment="raw",
    )
    if [date.fromisoformat(b["t"][:10]) for b in bars] != list(prior.index.date):
        raise ValueError("WARMUP_BARS_INCOMPLETE")
    limit, stop = terms(
        SimpleNamespace(
            warmup=[
                Daily(session=b["t"][:10], high=str(b["h"]), low=str(b["l"]), close=str(b["c"]))
                for b in bars
            ]
        )
    )
    trades, th = fetch("trades", start, start + timedelta(minutes=2))
    exchange_code = {"NYSE": "N", "Nasdaq": "Q"}[exchange]
    eligible = [
        r
        for r in trades
        if r["x"] == exchange_code
        and {"O", "Q"}.intersection(r["c"])
        and not {"Z", "T", "U"}.intersection(r["c"])
        and D(str(r["p"])) > 0
        and r["s"] > 0
        and start <= pd.Timestamp(r["t"]) <= start + timedelta(minutes=2)
    ]
    if len({r["p"] for r in eligible}) != 1:
        raise ValueError("PRIMARY_OPEN_UNKNOWN")
    trade = min(eligible, key=lambda r: pd.Timestamp(r["t"]))
    lo = pd.Timestamp(trade["t"])
    quotes, qh = fetch("quotes", lo, lo + timedelta(seconds=10))
    quote = next(
        (
            q
            for q in quotes
            if lo <= pd.Timestamp(q["t"]) <= lo + timedelta(seconds=10)
            and q["c"] == ["R"]
            and 0 < q["bp"] <= q["ap"]
            and min(q["bs"], q["as"]) > 0
        ),
        None,
    )
    if quote is None:
        raise ValueError("OPENING_QUOTE_UNKNOWN")
    passes = within_bounds(
        ProtectedEntry(limit, stop), D(str(trade["p"])), D(str(quote["bp"])), D(str(quote["ap"]))
    )
    return dict(
        state="PRICE_CHECK_PASSED" if passes else "PRICE_CHECK_BLOCKED",
        limit=str(limit),
        stop=str(stop),
        symbol=sym,
        primaryOpen=trade,
        firstQuote=quote,
        session=start.date().isoformat(),
        pageHashes=bh + th + qh,
    )


def run(path):
    raw = path.read_bytes()
    if path.name != f"original-review-{sha256(raw).hexdigest()}.json":
        raise ValueError("Receipt digest mismatch")
    items = json.loads(raw)["items"]
    day = "2022-07-01"
    dest = path.parent / "opening-check-20220705"
    dest.mkdir(exist_ok=True, mode=0o700)
    report = []
    with httpx.Client(
        headers={
            "APCA-API-KEY-ID": os.environ["ALPACA_KEY_ID"],
            "APCA-API-SECRET-KEY": os.environ["ALPACA_SECRET_KEY"],
        },
        timeout=30,
        follow_redirects=False,
        trust_env=False,
    ) as client:
        for item in items:
            if item["filed"] != day:
                continue
            result = dict(accession=item["accession"], state=item["status"])
            if item["status"] == "EPS_AND_COVER_MATCH":
                try:
                    result.update(inspect(client, item, dest))
                except (ValueError, httpx.HTTPError) as e:
                    result.update(state="MARKET_DATA_UNVERIFIED", reason=str(e))
            report.append(result)
    blob = json.dumps(
        dict(reviewSha256=sha256(raw).hexdigest(), rows=report, executionAuthority="NONE"),
        sort_keys=True,
        indent=2,
    ).encode()
    receipt = dest / (sha256(blob).hexdigest() + ".json")
    receipt.write_bytes(blob)
    for r in report:
        print(
            r.get("symbol", r["accession"]),
            r["state"],
            r.get("reason", ""),
            r.get("limit", ""),
            r.get("stop", ""),
            r.get("primaryOpen", {}).get("p"),
        )
    print(receipt, dict(Counter(r["state"] for r in report)))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("review", type=Path)
    run(p.parse_args().review)
