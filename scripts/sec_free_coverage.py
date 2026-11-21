"""AR-006: read-only historical source coverage, separate from performance trials."""

import argparse
import json
import os
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import httpx


def spy_distribution(path, ex_date):
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    with ZipFile(path) as z:
        strings = ["".join(s.itertext()) for s in ET.fromstring(z.read("xl/sharedStrings.xml"))]
        matches = []
        for row in ET.fromstring(z.read("xl/worksheets/sheet1.xml")).iter(ns + "row"):
            cells = {}
            for c in row.findall(ns + "c"):
                col = re.sub("[0-9]+$", "", c.attrib["r"])
                v = c.findtext(ns + "v", "")
                cells[col] = (strings[int(v)] if c.get("t") == "s" else v).strip()
            if row.get("r") == "1":
                if [cells.get(k) for k in "BCDGHI"] != [
                    "TICKER",
                    "CUSIP",
                    "EX-DATE",
                    "DIVIDEND ($)",
                    "SHORT TERM CAPITAL GAIN ($)",
                    "LONG TERM CAPITAL GAIN ($)",
                ]:
                    raise ValueError("Unexpected distribution schema")
            if (cells.get("B"), cells.get("C"), cells.get("D")) == (
                "SPY",
                "78462F103",
                ex_date.strftime("%m/%d/%Y"),
            ):
                matches.append(sum(Decimal(cells.get(k) or "0") for k in "GHI"))
    if len(matches) != 1 or not matches[0].is_finite() or matches[0] <= 0:
        raise ValueError("Expected one positive distribution")
    return matches[0]


def read_pages(client, kind, sym, params, archive):
    url = f"https://data.alpaca.markets/v2/stocks/{kind}"
    query = dict(feed="sip", symbols=sym, limit=1000, sort="asc") | params
    if query["feed"] not in {"iex","sip"} or query["symbols"]!=sym:
        raise ValueError("INVALID_DATA_REQUEST")
    rows, hashes, tokens = [], [], set()
    for _ in range(30):
        r = client.get(url, params=query)
        if r.status_code != 200:
            raise ValueError(f"HTTP_{r.status_code}")
        body = r.json()
        part = body.get(kind)
        if not isinstance(part, dict) or set(part) - {sym}:
            raise ValueError("SYMBOL_MISMATCH")
        h = sha256(r.content).hexdigest()
        (archive / f"{h}.json").write_bytes(r.content)
        hashes.append(h)
        rows.extend(part.get(sym, []))
        if "next_page_token" not in body:
            raise ValueError("PAGINATION_UNKNOWN")
        token = body["next_page_token"]
        if token is None:
            if not rows:
                raise ValueError("NO_ROWS")
            return rows, hashes
        if not isinstance(token, str) or not token or token in tokens:
            raise ValueError("REPEATED_PAGE")
        tokens.add(token)
        query["page_token"] = token
    raise ValueError("PAGE_LIMIT")


def run(archive, workbook):
    archive.mkdir(mode=0o700, parents=True, exist_ok=True)
    ex = date(2022, 9, 16)
    distribution = spy_distribution(workbook, ex)
    report = dict(
        purpose="AR-006 COVERAGE ONLY",
        observedAt=datetime.now(UTC).isoformat(),
        distribution={
            "exDate": ex.isoformat(),
            "usd": str(distribution),
            "sha256": sha256(workbook.read_bytes()).hexdigest(),
        },
        cases={},
    )
    headers = {
        k: os.environ.get(env, "")
        for k, env in [
            ("APCA-API-KEY-ID", "ALPACA_KEY_ID"),
            ("APCA-API-SECRET-KEY", "ALPACA_SECRET_KEY"),
        ]
    }
    with httpx.Client(headers=headers, timeout=20, follow_redirects=False, trust_env=False) as c:
        for sym, day in [
            ("CTXS", "2022-09-29"),
            ("FB", "2022-06-08"),
            ("META", "2022-06-09"),
            ("NVDA", "2024-06-07"),
            ("NVDA", "2024-06-10"),
            ("SPY", "2022-09-16"),
        ]:
            evidence = {}
            report["cases"][sym + ":" + day] = evidence
            for kind in ["quotes", "trades"]:
                try:
                    if not all(headers.values()):
                        raise ValueError("MARKET_DATA_AUTH_REQUIRED")
                    lo, hi = day + "T14:00:00Z", day + "T14:00:02Z"
                    rows, hashes = read_pages(
                        c, kind, sym, dict(asof=day, start=lo, end=hi), archive
                    )
                    for r in rows:
                        t = datetime.fromisoformat(r["t"].replace("Z", "+00:00"))
                        if not datetime.fromisoformat(lo) <= t <= datetime.fromisoformat(hi):
                            raise ValueError("TIMESTAMP_MISMATCH")
                        if kind == "quotes" and not (
                            0 < r["bp"] <= r["ap"] and min(r["bs"], r["as"]) > 0
                        ):
                            raise ValueError("UNUSABLE_QUOTE")
                        if kind == "trades" and not (r["p"] > 0 and r["s"] > 0):
                            raise ValueError("UNUSABLE_TRADE")
                    evidence[kind] = dict(state="OBSERVED", rows=len(rows), pageHashes=hashes)
                except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                    evidence[kind] = dict(
                        state="UNVERIFIED",
                        reason=str(exc) if type(exc) is ValueError else type(exc).__name__,
                    )
        try:
            if not all(headers.values()):
                raise ValueError("MARKET_DATA_AUTH_REQUIRED")
            rows, hashes = read_pages(
                c,
                "bars",
                "SPY",
                dict(
                    asof=ex.isoformat(),
                    timeframe="1Day",
                    adjustment="raw",
                    start="2022-09-15T04:00:00Z",
                    end="2022-09-17T04:00:00Z",
                ),
                archive,
            )
            if [r["t"][:10] for r in rows] != ["2022-09-15", "2022-09-16"]:
                raise ValueError("BENCHMARK_DATES")
            p0, p1 = (Decimal(str(r["c"])) for r in rows)
            if min(p0, p1) <= 0:
                raise ValueError("BENCHMARK_PRICE")
            report["spyReturn"] = dict(
                state="OBSERVED",
                priorClose=str(p0),
                close=str(p1),
                pageHashes=hashes,
                exDateReinvestedReturn=str((p1 + distribution) / p0 - 1),
            )
        except (httpx.HTTPError, ValueError, ArithmeticError, KeyError, TypeError) as exc:
            report["spyReturn"] = dict(
                state="UNVERIFIED",
                reason=str(exc) if type(exc) is ValueError else type(exc).__name__,
            )
    raw = json.dumps(report, indent=2, sort_keys=True).encode()
    receipt = archive / f"coverage-{sha256(raw).hexdigest()}.json"
    receipt.write_bytes(raw)
    print(raw.decode(), "\nReceipt:", receipt)
    return (
        all(x["state"] == "OBSERVED" for v in report["cases"].values() for x in v.values())
        and report["spyReturn"]["state"] == "OBSERVED"
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--archive", type=Path, required=True)
    p.add_argument("--workbook", type=Path, required=True)
    args = p.parse_args()
    raise SystemExit(0 if run(args.archive, args.workbook) else 2)
