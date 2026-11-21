"""AR-006: reproduce the reviewed Basic cohort using cached IEX decisions and SIP execution tape."""

import json
from hashlib import sha256

import httpx

from app.research.citrix_case import ROOT, Tape, run
from app.research.sec_basic_entry import BASIC_VERSION
from app.research.sec_shared_case import OPENING, account, reserve
from scripts.free_plan_openings import verified_file


def main():
    h = "e8a6cfde9d9b214a8c63189efa138f4362e659782eb64277ab68dc079a1397b8"
    d = ROOT / "basic-iex-v1"
    pilot = verified_file(d / (h + ".json"), h)
    if pilot["sourceReceipt"] != OPENING:
        raise ValueError("Pilot revision mismatch")
    old = verified_file(ROOT / "opening-check-20220705" / (OPENING + ".json"), OPENING)
    cases = {r["accession"]: r for r in old["rows"]}
    inputs = []
    for r in pilot["rows"]:
        if r["state"] != "PRICE_CHECK_PASSED":
            continue
        symbol = r["symbol"]
        page = r["quotePages"][0]
        quote = verified_file(d / (page + ".json"), page)["quotes"][symbol][0]
        inputs.append(
            cases[r["accession"]]
            | dict(
                firstQuote=quote,
                basicVersion=BASIC_VERSION,
                filing={"accession": r["accession"], "filed": "2022-07-01"},
            )
        )
    orders = reserve(inputs)
    legs = {}
    pages = {}
    with httpx.Client() as offline:
        for r in inputs:
            sym = r["symbol"]
            t = Tape(offline, sym, "2022-07-05", ROOT / "shared-20220705")
            legs[sym] = run(t, cohort=r | orders[sym] | dict(exchange=r["primaryOpen"]["x"]))
            pages.update(t.pages)
    report = dict(
        source=h,
        scope="BASIC_DEVELOPMENT_ONLY",
        screening=pilot["rows"],
        orders=orders,
        legs=legs,
        sourcePages=pages,
        ledger=account(orders, legs),
        executionAuthority="NONE",
    )
    raw = json.dumps(report, sort_keys=True, indent=2).encode()
    path = d / f"costed-{sha256(raw).hexdigest()}.json"
    path.write_bytes(raw)
    print(path, report["ledger"], {k: (v["state"], v.get("gapAt")) for k, v in legs.items()})


if __name__ == "__main__":
    main()
