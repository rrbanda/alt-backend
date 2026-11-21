"""AR-004/006: one development account, with cash/sector/heat reserved before fills."""

import json
import os
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal as D
from hashlib import sha256

import httpx
import pandas as pd
import pandas_market_calendars as calendars

from app.research.citrix_case import MODEL, ROOT, Tape, run
from app.services.strategy_execution_policy import ProtectedEntry, size_limits

OPENING = "c058a5b567d731be26e293e8536d3a98f9ab53644e7a4c0f8934fabebf69df21"
BUCKET = {"MU": "TECH", "JBL": "TECH", "EBF": "INDUSTRIAL"}


def reserve(rows):
    cash = D(MODEL["initialCashUsd"])
    heat = D(MODEL["heatRoomUsd"])
    room = defaultdict(lambda: D(MODEL["sectorRoomUsd"]))
    rows = sorted(rows, key=lambda r: (pd.Timestamp(r["firstQuote"]["t"]), r["accession"]))
    # All decisions here predate the earliest permitted fill. Do not apply
    # this batch shortcut to a cohort whose decisions and fills interleave.
    first, last = (pd.Timestamp(r["firstQuote"]["t"]) for r in (rows[0], rows[-1]))
    if (last - first).total_seconds() >= MODEL["entryLatencySec"]:
        raise ValueError("Interleaved decisions")
    orders = {}
    for r in rows:
        s = r["symbol"]
        bucket = BUCKET[s]
        if s in orders:
            raise ValueError("Duplicate instrument")
        b, st = D(r["limit"]), D(r["stop"])
        fees = 2 * D(MODEL["feePerOrderUsd"])
        limits = size_limits(
            ProtectedEntry(b, st),
            cash=cash,
            sector=room[bucket],
            risk=D(MODEL["initialCashUsd"]) * D(MODEL["riskFraction"]),
            heat=heat,
            fees=fees,
        )
        n = min(limits.values())
        commit = b * n + (fees if n else 0)
        cash -= commit
        room[bucket] -= n * b
        heat -= n * (b - st) + (fees if n else 0)
        orders[s] = dict(
            requested=n,
            capacity=limits,
            decisionAt=r["firstQuote"]["t"],
            reservedUsd=str(commit),
            remainingAvailableCash=str(cash),
            sector=bucket,
            remainingSectorUsd=str(room[bucket]),
            remainingHeatUsd=str(heat),
        )
    return orders


def account(orders, legs):
    cash = D(MODEL["initialCashUsd"])
    fees = D(0)
    events = []
    owned = defaultdict(int)
    for s, r in legs.items():
        for t, action, n, px, fee in r["simulatedFills"]:
            events.append((pd.Timestamp(t), s, action, n, D(px), D(fee)))
    journal = []
    for t, s, action, n, px, fee in sorted(events, key=lambda e: e[0]):
        units = n if action == "BUY" else -n
        owned[s] += units
        cash -= units * px + fee
        fees += fee
        if not 0 <= owned[s] <= orders[s]["requested"] or cash < 0:
            raise ValueError("Portfolio mismatch")
        journal.append(
            dict(
                at=t.isoformat(),
                symbol=s,
                side=action,
                units=n,
                price=str(px),
                fee=str(fee),
                cashAfterBookedFills=str(cash),
                ownedAfter=owned[s],
            )
        )
    complete = all(
        r["state"]
        in {"DAY_EXPIRED", "SIMULATED_STOP_EXIT", "SIMULATED_AUCTION_EXIT", "CAPACITY_BLOCKED"}
        for r in legs.values()
    )
    return dict(
        fills=journal,
        feesUsd=str(fees),
        cashFromBookedFillsUsd=str(cash),
        lastEvidencedUnits=dict(owned),
        tradePnlAfterFeesUsd=str(cash - D(MODEL["initialCashUsd"]))
        if complete and not any(owned.values())
        else None,
    )


def main():
    path = ROOT / "opening-check-20220705" / (OPENING + ".json")
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != OPENING:
        raise ValueError("Opening receipt changed")
    rows = [r for r in json.loads(raw)["rows"] if r["state"] == "PRICE_CHECK_PASSED"]
    if {r["symbol"] for r in rows} != set(BUCKET):
        raise ValueError("Cohort changed")
    dest = ROOT / "shared-20220705"
    dest.mkdir(mode=0o700, exist_ok=True)
    orders = reserve(rows)
    legs = {}
    pages = {}
    with httpx.Client(
        headers={
            "APCA-API-KEY-ID": os.environ.get("ALPACA_KEY_ID", ""),
            "APCA-API-SECRET-KEY": os.environ.get("ALPACA_SECRET_KEY", ""),
        },
        timeout=45,
        trust_env=False,
        follow_redirects=False,
    ) as client:
        # Page cursors are sequential within a session. Fetch independent MU
        # sessions concurrently; replay order remains strictly chronological.
        if client.headers.get("APCA-API-KEY-ID"):
            sessions = calendars.get_calendar("NYSE").schedule(
                start_date="2022-07-05", end_date="2022-08-01"
            )

            def fetch_session(span):
                t = Tape(client, "MU", "2022-07-05", dest)
                for _ in t.rows("quotes", span.market_open, span.market_close, cache_only=True):
                    pass

            with ThreadPoolExecutor(max_workers=3) as pool:
                list(
                    pool.map(
                        fetch_session,
                        (
                            d
                            for _, d in sessions.iterrows()
                            if d.market_open.date().isoformat() >= "2022-07-15"
                        ),
                    )
                )
        for r in sorted(rows, key=lambda row: row["symbol"] == "MU"):
            s = r["symbol"]
            if s == "MU" and os.environ.get("CACHE_ONLY") == "1":
                span = sessions.iloc[-1]
                t = Tape(client, s, r["session"], dest)
                list(
                    t.rows(
                        "trades",
                        span.market_close,
                        span.market_close + pd.Timedelta(minutes=2),
                        cache_only=True,
                    )
                )
                print("Historical cache ready for offline replay")
                return
            o = orders[s]
            tape = Tape(client, s, r["session"], dest)
            if o["requested"]:
                legs[s] = run(
                    tape,
                    cohort=r
                    | o
                    | dict(
                        filing={"filed": "2022-07-01", "accession": r["accession"]},
                        exchange=r["primaryOpen"]["x"],
                    ),
                )
            else:
                legs[s] = dict(state="CAPACITY_BLOCKED", simulatedFills=[])
            pages.update(tape.pages)
    ledger = account(orders, legs)
    result = dict(
        policy=MODEL,
        openingReceipt=OPENING,
        buckets=BUCKET,
        reservations=orders,
        legs=legs,
        ledger=ledger,
        sourcePages=pages,
        scope="DEVELOPMENT_TRADE_CASH_FLOWS_ONLY",
    )
    raw = json.dumps(result, sort_keys=True, indent=2).encode()
    receipt = dest / (sha256(raw).hexdigest() + ".receipt.json")
    receipt.write_bytes(raw)
    print(receipt, ledger, {s: (r["state"], r.get("gapAt")) for s, r in legs.items()})


if __name__ == "__main__":
    main()
