"""AR-001/004/006: development-only, read-only CTXS filing-to-exit case.

Run: python -m app.research.citrix_case. Cached pages permit offline reproduction.
The scenario models one otherwise empty cash account; it is not a portfolio trial.
"""

import csv
import gzip
import json
import os
import time
from datetime import date, timedelta
from decimal import Decimal as D
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import httpx
import pandas as pd
import pandas_market_calendars as calendars

from app.research.sec_portfolio import Daily, terms
from app.services.strategy_execution_policy import ProtectedEntry, size_limits, within_bounds

ROOT = Path.home() / ".local/share/alpharadar/research/strat002-development/source-check-v1"
ACCESSION = "0000877890-22-000079"
DISPOSITIONS = "4cd464443d95febfa20d5c4ec0cde3301550c07c4d3e5ebebe57f0c8a4f1b4d5"
CASE = ROOT / "citrix-20220727"
MODEL = dict(
    initialCashUsd="10000",
    riskFraction="0.005",
    sectorRoomUsd="500",
    heatRoomUsd="500",
    feePerOrderUsd="1",
    slipPerShareUsd="0.01",
    entryLatencySec=2,
    stopLatencySec=3,
    modeledStopCancelLeadMinutes=15,
    maxRegularQuoteGapSec=120,
    warmupSessions=61,
    quoteCondition="R",
    source="HISTORICAL_SIP",
    executionAuthority="NONE",
)


def filing():
    p = (
        ROOT
        / "eps-dispositions-4bbfdc953177acf1a430a9f0a624dd8244bc81292d42872107d0446d06167c26.csv"
    )
    if sha256(p.read_bytes()).hexdigest() != DISPOSITIONS:
        raise ValueError("Census revision changed")
    with p.open() as f:
        rows = [r for r in csv.DictReader(f) if r["accession"] == ACCESSION]
    if len(rows) != 1 or (rows[0]["issuerCik"], rows[0]["filed"], rows[0]["disposition"]) != (
        "0000877890",
        "2022-07-26",
        "POSITIVE_EPS_REQUIRES_ORIGINAL",
    ):
        raise ValueError("Filing mismatch")
    return dict(
        **rows[0],
        symbol="CTXS",
        shareClass="NASDAQ Common Stock",
        currentEps="0.90",
        priorEps="0.50",
        original="https://www.sec.gov/Archives/edgar/data/877890/000087789022000079/ctxs-20220630.htm",
    )


class Tape:
    def __init__(self, client, symbol="CTXS", asof="2022-07-27", cache=CASE):
        self.c = client
        self.pages = {}
        self.symbol, self.asof, self.cache = symbol, asof, cache

    def rows(self, kind, start, end, *, cache_only=False, **extra):
        params = dict(
            symbols=self.symbol,
            start=start.isoformat(),
            end=end.isoformat(),
            asof=self.asof,
            feed="sip",
            sort="asc",
            limit=10000,
            **extra,
        )
        tokens = set()
        while True:
            key = sha256(json.dumps([kind, params], sort_keys=True).encode()).hexdigest()
            path = self.cache / (key + ".json.gz")
            if path.exists():
                raw = gzip.decompress(path.read_bytes())
            else:
                if not self.c.headers.get("APCA-API-KEY-ID"):
                    raise ValueError("Historical data auth required")
                r = self.c.get("https://data.alpaca.markets/v2/stocks/" + kind, params=params)
                if r.status_code == 429:
                    time.sleep(61)
                    r = self.c.get("https://data.alpaca.markets/v2/stocks/" + kind, params=params)
                r.raise_for_status()
                raw = r.content
                tmp = path.with_suffix(".partial")
                tmp.write_bytes(gzip.compress(raw, compresslevel=1))
                tmp.replace(path)
            body = json.loads(raw)
            self.pages[key] = sha256(raw).hexdigest()
            data = body[kind] or {}
            if set(data) - {self.symbol}:
                raise ValueError("Unexpected security")
            for row in () if cache_only else data.get(self.symbol, []):
                if not start <= pd.Timestamp(row["t"]) <= end:
                    raise ValueError("Outside query window")
                yield row
            token = body["next_page_token"]
            if token is None:
                return
            if not token or token in tokens or len(tokens) >= 1000:
                raise ValueError("Unresolved pagination")
            tokens.add(token)
            params["page_token"] = token


def auction(tape, open_, close_, opening, exchange="Q"):
    edge = open_ if opening else close_
    a, b = edge, edge + timedelta(minutes=2)
    rows = [
        r
        for r in tape.rows("trades", a, b)
        if r["x"] == exchange
        and ("Q" if opening else "6") in r["c"]
        and D(str(r["p"])) > 0
        and r["s"] > 0
    ]
    if not rows:
        return None
    if len({str(r["p"]) for r in rows}) != 1:
        raise ValueError("Ambiguous primary auction price")
    return rows[0]


def run(tape, *, cohort=None):
    f = filing() if cohort is None else cohort["filing"]
    nyse = calendars.get_calendar("NYSE").schedule(start_date="2022-04-01", end_date="2022-09-01")
    prior = nyse[nyse.index.date <= date.fromisoformat(f["filed"])].tail(MODEL["warmupSessions"])
    forward = nyse[nyse.index.date > date.fromisoformat(f["filed"])].head(20)
    daily = list(
        tape.rows(
            "bars",
            prior.market_open.iloc[0].normalize(),
            prior.market_close.iloc[-1],
            timeframe="1Day",
            adjustment="raw",
        )
    )
    if [r["t"][:10] for r in daily] != [d.date().isoformat() for d in prior.index]:
        raise ValueError("Incomplete ATR warmup")
    bound, stop = terms(
        SimpleNamespace(
            warmup=[
                Daily(session=r["t"][:10], high=str(r["h"]), low=str(r["l"]), close=str(r["c"]))
                for r in daily
            ]
        )
    )
    entry = ProtectedEntry(bound, stop)
    cap = size_limits(
        entry, cash=D("10000"), sector=D("500"), risk=D("50"), heat=D("500"), fees=D("2")
    )
    result = dict(
        filing=f,
        policy=MODEL,
        bound=str(bound),
        stop=str(stop),
        priorClose=str(daily[-1]["c"]),
        capacity=cap,
        entrySession=str(forward.index[0].date()),
        exitSession=str(forward.index[-1].date()),
        simulatedFills=[],
        state="NO_ENTRY",
        netPnlUsd=None,
    )
    lots = []
    pending = min(cap.values()) if cohort is None else cohort["requested"]
    if cohort:
        if (bound, stop) != (D(cohort["limit"]), D(cohort["stop"])):
            raise ValueError("Opening receipt and warmup disagree")
        result["capacity"] = cohort["capacity"]
    decision = None
    basis = proceeds = D(0)
    for i, (_, session) in enumerate(forward.iterrows()):
        start, end = session.market_open, session.market_close
        if i == 0:
            opening = auction(tape, start, end, True) if cohort is None else cohort["primaryOpen"]
            if not opening:
                result["state"] = "OPENING_PRINT_UNCONFIRMED"
                return result
            result["openingPrint"] = opening
            if cohort and cohort.get("basicVersion"):
                from app.research.sec_basic_entry import BASIC_VERSION, evaluate

                q = cohort["firstQuote"]
                decision = pd.Timestamp(q["t"])
                if (
                    cohort["basicVersion"] != BASIC_VERSION
                    or evaluate((start, end), decision, cohort["exchange"], [opening], q, entry)
                    != "PRICE_CHECK_PASSED"
                ):
                    raise ValueError("Basic decision evidence mismatch")
                result.update(decisionAt=str(decision), strategyVersion=BASIC_VERSION)
        last = max(start, decision) if i == 0 and decision is not None else start
        for q in tape.rows("quotes", start, end):
            t = pd.Timestamp(q["t"])
            if (
                i == 0
                and decision is not None
                and t < decision
                and cohort
                and cohort.get("basicVersion")
            ):
                continue
            if q.get("c") != ["R"] or not 0 < q["bp"] <= q["ap"] or min(q["bs"], q["as"]) <= 0:
                continue
            if (t - last).total_seconds() > MODEL["maxRegularQuoteGapSec"]:
                result.update(state="TAPE_COVERAGE_UNKNOWN", gapAt=str(t))
                return result
            if t < last:
                raise ValueError("Out-of-order quote")
            last = t
            bid, ask = D(str(q["bp"])), D(str(q["ap"]))
            if i == 0 and decision is None:
                if t < pd.Timestamp(opening["t"]):
                    continue
                decision = t
                if cohort and (
                    t != pd.Timestamp(cohort["firstQuote"]["t"]) or q != cohort["firstQuote"]
                ):
                    raise ValueError("Decision quote differs from pinned opening receipt")
                result["decisionAt"] = str(t)
                if not pending or not within_bounds(entry, D(str(opening["p"])), bid, ask):
                    result["state"] = "ENTRY_INELIGIBLE"
                    return result
                continue
            # Candidate auction procedure only: model cancellation at T-15m.
            # An elected/pending stop cannot be converted into an auction sell.
            before_cutoff = i < 19 or t < end - timedelta(minutes=15)
            depth = q["bs"] * 100  # CTXS 2022 round lot is 100 shares
            for lot in lots:
                if not lot["left"] or t < lot["working"]:
                    continue
                if before_cutoff:
                    lot["triggered"] |= bid <= stop
                if lot["triggered"] and depth:
                    n = min(depth, lot["left"])
                    px = bid - D(".01")
                    fee = D(1) if lot["left"] == lot["initial"] else D(0)
                    proceeds += n * px - fee
                    result["simulatedFills"].append([str(t), "STOP", n, str(px)])
                    if cohort:
                        result["simulatedFills"][-1].append(str(fee))
                    depth -= n
                    lot["left"] -= n
            if (
                i == 0
                and pending
                and decision is not None
                and t >= decision + timedelta(seconds=2)
                and t < end
                and ask + D(".01") <= bound
            ):
                n = min(pending, q["as"] * 100)
                px = ask + D(".01")
                basis += n * px + (D(1) if not lots else 0)
                pending -= n
                lots.append(
                    dict(left=n, initial=n, working=t + timedelta(seconds=3), triggered=False)
                )
                result["simulatedFills"].append([str(t), "BUY", n, str(px)])
                if cohort:
                    result["simulatedFills"][-1].append("1" if len(lots) == 1 else "0")
            if not pending and lots and not any(lot["left"] for lot in lots):
                result.update(state="SIMULATED_STOP_EXIT", netPnlUsd=str(proceeds - basis))
                return result
        if (end - last).total_seconds() > MODEL["maxRegularQuoteGapSec"]:
            result.update(state="TAPE_COVERAGE_UNKNOWN", gapAt=str(end))
            return result
        if i == 0:
            pending = 0
            if not lots:
                result["state"] = "DAY_EXPIRED"
                return result
        if not any(lot["left"] for lot in lots):
            result.update(state="SIMULATED_STOP_EXIT", netPnlUsd=str(proceeds - basis))
            return result
    n = sum(lot["left"] for lot in lots)
    cross = auction(tape, start, end, False, exchange=cohort["exchange"] if cohort else "Q")
    if not cross or cross["s"] < n or any(lot["left"] and lot["triggered"] for lot in lots):
        result["state"] = "EXIT_UNCONFIRMED"
        return result
    px = D(str(cross["p"])) - D(".01")
    result["closingPrint"] = cross
    result["simulatedFills"].append([cross["t"], "SESSION_20", n, str(px)])
    if cohort:
        result["simulatedFills"][-1].append("1")
    result.update(state="SIMULATED_AUCTION_EXIT", netPnlUsd=str(proceeds + n * px - D(1) - basis))
    return result


def main():
    CASE.mkdir(exist_ok=True, mode=0o700)
    with httpx.Client(
        headers={
            "APCA-API-KEY-ID": os.environ.get("ALPACA_KEY_ID", ""),
            "APCA-API-SECRET-KEY": os.environ.get("ALPACA_SECRET_KEY", ""),
        },
        timeout=30,
        follow_redirects=False,
        trust_env=False,
    ) as client:
        tape = Tape(client)
        result = run(tape)
        result["sourcePages"] = tape.pages
        raw = json.dumps(result, indent=2, sort_keys=True).encode()
        receipt = CASE / (sha256(raw).hexdigest() + ".receipt.json")
        receipt.write_bytes(raw)
        print(
            json.dumps({k: v for k, v in result.items() if k != "sourcePages"}, indent=2),
            "\nEvidence:",
            receipt,
        )


if __name__ == "__main__":
    main()
