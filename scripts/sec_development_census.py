"""AR-001/006: rebuild an accession census from the pinned Q3 2022 index mirror.

Development only. Unresolved securities or EPS facts remain in the population.
"""

import argparse
import csv
import re
from hashlib import sha256
from pathlib import Path

import pandas as pd

INDEX_HASH = "8713088f0541676325c581eda64afe58490e9f68cd1dc5ac09d789ccccf65f33"
SOURCE = "https://www.sec.gov/Archives/edgar/full-index/2022/QTR3/master.idx"


def census(path, output):
    if sha256(path.read_bytes()).hexdigest() != INDEX_HASH:
        raise ValueError("Index revision differs from the inspected mirror")
    data = pd.read_parquet(path)
    data = data.loc[(data["src"] == SOURCE) & (data["form_type"] == "10-Q")]
    records = {}
    for row in data.itertuples(index=False):
        matched = re.fullmatch(r"edgar/data/(\d+)/(\d{10}-\d{2}-\d{6})\.txt", row.filename)
        if (
            not matched
            or int(matched[1]) != row.cik
            or not "2022-07-01" <= row.date_filed <= "2022-09-30"
            or (matched[2], row.cik) in records
        ):
            raise ValueError("Ambiguous index record")
        records[matched[2], row.cik] = (str(row.cik).zfill(10), row.date_filed, row.filename)
    if len(records) != 6518:
        raise ValueError("Incomplete pinned census")
    with output.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(("accession", "issuerCik", "filed", "filingPath", "disposition"))
        w.writerows(
            (a, *v, "REQUIRES_FILING_AND_SECURITY_REVIEW") for (a, _), v in sorted(records.items())
        )
    return len(records), len({a for a, _ in records}), len({v[0] for v in records.values()})


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("index", type=Path)
    p.add_argument("output", type=Path)
    args = p.parse_args()
    print(census(args.index, args.output))
