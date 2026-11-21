"""Read-only development replay of the 2022-07-05 Alpaca Basic cohort."""

import json
import os
from collections import Counter
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import httpx
import pandas as pd

from app.research.sec_basic_entry import POLICY, evaluate, window
from app.services.sec_sessions import entry_window
from app.services.strategy_execution_policy import ProtectedEntry
from scripts.free_plan_openings import review_items, verified_file
from scripts.sec_free_coverage import read_pages


def main():
    root = Path.home() / ".local/share/alpharadar/research/strat002-development/source-check-v1"
    prior = "c058a5b567d731be26e293e8536d3a98f9ab53644e7a4c0f8934fabebf69df21"
    cached = root / "opening-check-20220705"
    source = verified_file(cached / (prior + ".json"), prior)
    _, items = review_items(root / f"original-review-{source['reviewSha256']}.json")
    cohort = {r["accession"]: r for r in items if r["filed"] == "2022-07-01"}
    if set(cohort) != {r["accession"] for r in source["rows"]}:
        raise ValueError("Cohort mismatch")
    dest = root / "basic-iex-v1"
    dest.mkdir(mode=0o700, exist_ok=True)
    result = []
    with httpx.Client(
        headers={
            "APCA-API-KEY-ID": os.environ["ALPACA_KEY_ID"],
            "APCA-API-SECRET-KEY": os.environ["ALPACA_SECRET_KEY"],
        },
        timeout=30,
        trust_env=False,
        follow_redirects=False,
    ) as c:
        for old in source["rows"]:
            i = cohort[old["accession"]]
            row = dict(accession=i["accession"], state=i["status"])
            if i["status"] == "EPS_AND_COVER_MATCH":
                _, symbol, exchange = i["originalReview"]["classes"][0]
                session = entry_window(pd.Timestamp(i["filed"]).date())
                due, deadline = window(session)
                row.update(symbol=symbol, decisionWindow=[due.isoformat(), deadline.isoformat()])
                # Re-evaluate opening conditions from all recorded SIP trades.
                tape = []
                for h in old["pageHashes"]:
                    tape.extend(
                        verified_file(cached / (h + ".json"), h).get("trades", {}).get(symbol, [])
                    )
                try:
                    quotes, qh = read_pages(
                        c,
                        "quotes",
                        symbol,
                        dict(
                            asof=due.date().isoformat(),
                            feed="iex",
                            start=due.isoformat(),
                            end=deadline.isoformat(),
                        ),
                        dest,
                    )
                    # One decision on the first observed update; no search for a favorable price.
                    q = quotes[0]
                    row.update(
                        state=evaluate(
                            session,
                            pd.Timestamp(q["t"]),
                            {"NYSE": "N", "Nasdaq": "Q"}[exchange],
                            tape,
                            q,
                            ProtectedEntry(Decimal(old["limit"]), Decimal(old["stop"])),
                        ),
                        quoteAt=q["t"],
                        bid=q["bp"],
                        ask=q["ap"],
                        quotePages=qh,
                        limit=old["limit"],
                        stop=old["stop"],
                    )
                except ValueError as exc:
                    row.update(
                        state="IEX_QUOTE_UNAVAILABLE"
                        if str(exc) == "NO_ROWS"
                        else "DATA_UNVERIFIED",
                        reason=str(exc),
                    )
            result.append(row)
    raw = json.dumps(
        dict(
            policy=POLICY,
            sourceReceipt=prior,
            rows=result,
            executionAuthority="NONE",
            evidence="HISTORICAL_DEVELOPMENT",
        ),
        indent=2,
        sort_keys=True,
    ).encode()
    out = dest / (sha256(raw).hexdigest() + ".json")
    out.write_bytes(raw)
    print(
        out,
        dict(Counter(r["state"] for r in result)),
        [(r.get("symbol"), r["state"]) for r in result],
    )


if __name__ == "__main__":
    main()
