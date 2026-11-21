"""AR-001/006: compare reviewed originals to the manual FSDS archive. No broker I/O."""

import argparse
import json
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from zipfile import ZipFile

from scripts.sec_quarter_intake import rows


def compare(review, values):
    if "eps" not in review:
        return review["status"]
    ends = [date.fromisoformat(x) for x in review["ends"]]
    if not 357 <= (ends[0] - ends[1]).days <= 373:
        return "NON_COMPARABLE_ORIGINAL"
    for end, eps in zip(ends, review["eps"], strict=True):
        # FSDS rounds fiscal dates to month ends (including into the prior
        # month for an early-June actual). Match uniquely in a bounded range.
        nearby = [v for day, v in values.items() if abs((day - end).days) <= 7]
        if nearby != [{Decimal(eps)}]:
            return "ORIGINAL_ARCHIVE_CONFLICT"
    if Decimal(review["eps"][0]) <= Decimal(review["eps"][1]):
        return "ORIGINAL_NON_GROWTH"
    return "EPS_MATCH_CLASS_AMBIGUOUS" if len(review["classes"]) != 1 else "EPS_AND_COVER_MATCH"


def run(root, archive, notes):
    queue_hash = "2d17c9849a546e676c62aea01d40b090cf154761c8c90f801b3c1b717f973f8a"
    blob = (root / f"filing-review-{queue_hash}.json").read_bytes()
    archive_hash = sha256(archive.read_bytes()).hexdigest()
    if (
        sha256(blob).hexdigest() != queue_hash
        or archive_hash != "4bbfdc953177acf1a430a9f0a624dd8244bc81292d42872107d0446d06167c26"
    ):
        raise ValueError("Development inputs changed")
    queue = json.loads(blob)
    spec = json.loads(notes.read_bytes())
    cohort = {(x["issuerCik"], x["accession"]) for x in queue if x["filed"] == spec["filed"]}
    reviews = {(x["cik"], x["accession"]): x for x in spec["reviews"]}
    if set(reviews) != cohort or len(reviews) != len(spec["reviews"]):
        raise ValueError("Incomplete cohort")
    facts = defaultdict(lambda: defaultdict(set))
    ids = {a for _, a in cohort}
    with ZipFile(archive) as z:
        subs = {r["adsh"]: r for r in rows(z, "sub.txt") if r["adsh"] in ids}
        for r in rows(z, "num.txt"):
            if (
                r["adsh"] in ids
                and r["tag"] == "EarningsPerShareDiluted"
                and r["version"].startswith("us-gaap/")
                and r["qtrs"] == "1"
                and r["uom"] in {"USD", "USD/shares"}
                and not r["coreg"]
                and not r.get("segments")
                and r["value"]
            ):
                facts[r["adsh"]][date.fromisoformat(r["ddate"])].add(Decimal(r["value"]))
    for item in queue:
        cik, a = item["issuerCik"], item["accession"]
        if (cik, a) not in reviews:
            continue
        r = reviews[cik, a]
        if (
            subs[a]["cik"].zfill(10) != cik
            or subs[a]["filed"] != item["filed"].replace("-", "")
            or subs[a]["form"] != "10-Q"
            or subs[a]["instance"] != r["document"].replace(".htm", "_htm.xml")
        ):
            raise ValueError("Source accession mismatch")
        item.update(
            status=compare(r, facts[a]),
            originalReview=r,
            originalDocument=item["originalIndex"].rsplit("/", 1)[0] + "/" + r["document"],
        )
    raw = json.dumps(
        dict(
            sourceQueue=queue_hash,
            archive=archive_hash,
            reviewDigest=sha256(notes.read_bytes()).hexdigest(),
            items=queue,
        ),
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    path = root / f"original-review-{sha256(raw).hexdigest()}.json"
    path.write_bytes(raw)
    return path, dict(Counter(r["status"] for r in queue))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ["root", "archive", "notes"]:
        p.add_argument(name, type=Path)
    args = p.parse_args()
    print(run(args.root, args.archive, args.notes))
