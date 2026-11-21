"""Reconcile one development filing census with SEC quarterly face-statement data.

The flattened NUM periods are rounded. Candidate comparisons still need original
filing contexts, share-class attribution and security-history checks before replay.
"""

import argparse
import csv
import io
import json
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import BadZipFile, ZipFile

CENSUS_HASH = "c25e40a118e34b36bb2d31718d609205b96c1934c57dd095ad1c8245fdaa36a6"


def rows(z, member):
    with z.open(member) as fp:
        yield from csv.DictReader(io.TextIOWrapper(fp, encoding="utf-8-sig"), delimiter="\t")


def disposition(issuer, fields, values):
    if fields is None:
        return "NO_SUBMISSION_IN_EXTRACT"
    if (
        fields["form"] != "10-Q"
        or str(fields["cik"]).zfill(10) != issuer["issuerCik"]
        or fields["filed"] != issuer["filed"].replace("-", "")
    ):
        return "REGISTRANT_OR_DATE_MISMATCH"
    end = date.fromisoformat(fields["period"])
    current = values.get(end, set())
    previous = [v for day, v in values.items() if 357 <= (end - day).days <= 373]
    if len(current) != 1 or len(previous) != 1 or len(previous[0]) != 1:
        return "MISSING_OR_AMBIGUOUS_EPS"
    return (
        "POSITIVE_EPS_REQUIRES_ORIGINAL"
        if next(iter(current)) > next(iter(previous[0]))
        else "NON_GROWTH_REQUIRES_ORIGINAL"
    )


def reconcile(archive, census, dest):
    with census.open() as f:
        population = list(csv.DictReader(f))
    accessions = {r["accession"] for r in population}
    with ZipFile(archive) as z:
        for name in ("num.txt", "sub.txt"):
            if z.namelist().count(name) != 1:
                raise ValueError(f"Expected one {name}")
        sub = {}
        for r in rows(z, "sub.txt"):
            if r["adsh"] in accessions:
                if r["adsh"] in sub:
                    raise ValueError("Duplicate submission")
                sub[r["adsh"]] = r
        if not sub:
            raise ValueError("No submissions matched the 2022 Q3 census; check the archive quarter")
        values = defaultdict(lambda: defaultdict(set))
        for r in rows(z, "num.txt"):
            if (
                r["adsh"] not in sub
                or r["tag"] != "EarningsPerShareDiluted"
                or not r["version"].startswith("us-gaap/")
                or r["qtrs"] != "1"
                # FSDS NUM flattens this per-share concept to its currency.
                # Only accepted for the exact US GAAP diluted EPS tag above.
                or r["uom"] not in {"USD", "USD/shares"}
                or r["coreg"]
                or r.get("segments")
                or not r["value"]
            ):
                continue
            v = Decimal(r["value"])
            if not v.is_finite():
                raise ValueError("Nonfinite EPS")
            values[r["adsh"]][date.fromisoformat(r["ddate"])].add(v)
    counts = Counter()
    with NamedTemporaryFile("w", dir=dest.parent, newline="", delete=False) as f:
        writer = csv.DictWriter(f, fieldnames=population[0].keys())
        writer.writeheader()
        for r in population:
            a = r["accession"]
            state = disposition(r, sub.get(a), values[a])
            counts[state] += 1
            writer.writerow(r | {"disposition": state})
    Path(f.name).replace(dest)
    return dict(counts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "directory", type=Path, help="Directory containing the pinned 2022 Q3 census.csv"
    )
    parser.add_argument(
        "archive", type=Path, help="Manually downloaded SEC 2022 Q3 financial statements ZIP"
    )
    args = parser.parse_args()
    d, archive = args.directory, args.archive
    try:
        census = d / "census.csv"
        if sha256(census.read_bytes()).hexdigest() != CENSUS_HASH:
            raise ValueError("Unexpected census revision")
        h = sha256(archive.read_bytes()).hexdigest()
        output = d / f"eps-dispositions-{h}.csv"
        counts = reconcile(archive, census, output)
        receipt = dict(
            archiveSha256=h,
            censusSha256=CENSUS_HASH,
            counts=counts,
            rows=sum(counts.values()),
            outputSha256=sha256(output.read_bytes()).hexdigest(),
            source="MANUAL_LOCAL_ZIP",
            quarter="2022Q3",
        )
        (d / f"intake-{h}.json").write_text(json.dumps(receipt, sort_keys=True, indent=2))
        print(receipt)
    except (ValueError, OSError, BadZipFile, KeyError) as exc:
        parser.exit(2, f"Local import failed: {exc}\n")
