"""AR-001/004/006: chronological development continuation from the pinned shared ledger.

Never carry a future exit back into an earlier cohort. If the preceding simulated
book becomes indeterminate, retain evidence and stop new allocations.
"""

import json
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal as D
from hashlib import sha256
from zipfile import ZipFile

import pandas as pd

from app.research.citrix_case import ROOT
from scripts.sec_quarter_intake import rows

SHARED = "975f082860e8afc6db2eb9f480d0e0f4591277e3af7cd854debcfeb79131fb1d"
REVIEW = "39db3136843c960479fca52d29fb8929539c87f857ba9b3dcb2fc367065f7689"
ARCHIVE = "4bbfdc953177acf1a430a9f0a624dd8244bc81292d42872107d0446d06167c26"


def pinned(path, digest):
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != digest:
        raise ValueError("Evidence revision changed")
    return json.loads(raw)


def asof(report, at):
    cash = D(report["policy"]["initialCashUsd"])
    owned = Counter()
    for f in report["ledger"]["fills"]:
        if pd.Timestamp(f["at"]) >= at:
            continue
        if f["side"] not in {"BUY", "STOP", "SESSION_20"}:
            raise ValueError("Unknown fill role")
        n = f["units"] * (1 if f["side"] == "BUY" else -1)
        owned[f["symbol"]] += n
        cash -= n * D(f["price"]) + D(f["fee"])
        if owned[f["symbol"]] < 0 or cash != D(f["cashAfterBookedFills"]):
            raise ValueError("Cash or unit mismatch")
    unknown = sorted(
        s for s, r in report["legs"].items() if r.get("gapAt") and pd.Timestamp(r["gapAt"]) <= at
    )
    return dict(
        cashFromBookedFillsUsd=str(cash),
        lastEvidencedUnits=dict(owned),
        unknownLegs=unknown,
        availableForNewOrdersUsd=None,
        allocationState="UNRESOLVED_PRIOR_POSITION" if unknown else "FRESH_PREFLIGHT_REQUIRED",
    )


def inspect_archive(archive, items):
    if sha256(archive.read_bytes()).hexdigest() != ARCHIVE:
        raise ValueError("SEC archive revision changed")
    wanted = {r["accession"] for r in items}
    with ZipFile(archive) as z:
        subs = {r["adsh"]: r for r in rows(z, "sub.txt") if r["adsh"] in wanted}
        # Require the taxonomy version and concept in an income-statement
        # presentation as well as in the consolidated one-quarter numeric facts.
        tags = {
            (r["adsh"], r["version"])
            for r in rows(z, "pre.txt")
            if r["adsh"] in wanted
            and r["stmt"] == "IS"
            and r["tag"] == "EarningsPerShareDiluted"
            and r["inpth"] == "0"
        }
        v = defaultdict(lambda: defaultdict(set))
        for r in rows(z, "num.txt"):
            if (
                (r["adsh"], r["version"]) in tags
                and r["version"].startswith("us-gaap/")
                and r["tag"] == "EarningsPerShareDiluted"
                and r["qtrs"] == "1"
                and r["uom"] in {"USD", "USD/shares"}
                and not r["coreg"]
                and not r.get("segments")
                and r["value"]
            ):
                v[r["adsh"]][date.fromisoformat(r["ddate"])].add(D(r["value"]))
    audit = {}
    for item in items:
        key = item["issuerCik"], item["accession"]
        a = key[1]
        s = subs[a]
        if (
            s["cik"].zfill(10) != key[0]
            or s["form"] != "10-Q"
            or s["filed"] != item["filed"].replace("-", "")
        ):
            raise ValueError("Registrant or filing conflict")
        end = date.fromisoformat(s["period"])
        cur = v[a].get(end, set())
        prev = [(d, vs) for d, vs in v[a].items() if 357 <= (end - d).days <= 373]
        row = dict(issuer=s["name"], documentInstance=s["instance"], archiveCheck="UNRESOLVED")
        if len(cur) == 1 and len(prev) == 1 and len(prev[0][1]) == 1:
            c, p = next(iter(cur)), next(iter(prev[0][1]))
            row.update(
                currentUsd=str(c),
                priorUsd=str(p),
                currentRoundedEnd=str(end),
                priorRoundedEnd=str(prev[0][0]),
                archiveCheck="POSITIVE_STATEMENT_TIE" if c > p else "CONFLICT",
            )
        audit[key] = row
    return audit


def main(root, archive):
    report = pinned(root / "shared-20220705" / (SHARED + ".receipt.json"), SHARED)
    items = pinned(root / f"original-review-{REVIEW}.json", REVIEW)["items"]
    audit = inspect_archive(archive, items)
    days = defaultdict(list)
    for r in items:
        key = r["issuerCik"], r["accession"]
        days[r["sessionOpen"]].append(
            dict(
                accession=key[1],
                issuerCik=key[0],
                originalReviewStatus=r["status"],
                archiveEvidence=audit[key],
            )
        )
    sessions = []
    for start, batch in sorted(days.items()):
        first = (
            pd.Timestamp(start).date().isoformat()
            == next(iter(report["legs"].values()))["entrySession"]
        )
        book = asof(report, pd.Timestamp(start))
        if not first and not book["unknownLegs"]:
            raise ValueError("Unblocked continuation needs new decision")
        sessions.append(
            dict(
                sessionOpen=start,
                bookAtOpen=book,
                candidates=batch,
                disposition="ALREADY_REPLAYED" if first else "NEW_EXPOSURE_BLOCKED",
            )
        )
    summary = dict(
        cohorts=len(sessions),
        candidates=len(items),
        archiveChecks=dict(Counter(r["archiveCheck"] for r in audit.values())),
        blockedLaterCandidates=sum(
            len(s["candidates"]) for s in sessions if s["disposition"] == "NEW_EXPOSURE_BLOCKED"
        ),
        portfolioPnlUsd=None,
    )
    raw = json.dumps(
        dict(
            inputs=[SHARED, REVIEW, ARCHIVE],
            scope="DEVELOPMENT_ONLY",
            summary=summary,
            sessions=sessions,
        ),
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    receipt = root / f"quarter-carry-{sha256(raw).hexdigest()}.json"
    receipt.write_bytes(raw)
    print(receipt, summary, sessions[1])


if __name__ == "__main__":
    from pathlib import Path

    main(ROOT, Path.home() / "Downloads/2022q3.zip")
