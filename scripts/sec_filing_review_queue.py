"""Local SEC development queue. Retain the exact accession, registrant and session."""

import argparse
import csv
import json
from collections import Counter
from datetime import date
from hashlib import sha256
from pathlib import Path

from app.services.sec_sessions import entry_window


def build(directory):
    archive_hash = "4bbfdc953177acf1a430a9f0a624dd8244bc81292d42872107d0446d06167c26"
    source = directory / f"eps-dispositions-{archive_hash}.csv"
    intake = json.loads((directory / f"intake-{archive_hash}.json").read_text())
    if sha256(source.read_bytes()).hexdigest() != intake["outputSha256"]:
        raise ValueError("Dispositions changed")
    queue = []
    reasons = Counter()
    seen = set()
    with source.open() as f:
        for row in csv.DictReader(f):
            k = row["issuerCik"], row["accession"]
            if k in seen:
                raise ValueError("Duplicate filing/registrant")
            seen.add(k)
            reasons[row["disposition"]] += 1
            if row["disposition"] != "POSITIVE_EPS_REQUIRES_ORIGINAL":
                continue
            cik, accession = k
            base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}"
            folder = accession.replace("-", "")
            start, end = entry_window(date.fromisoformat(row["filed"]))
            queue.append(
                dict(
                    issuerCik=cik,
                    accession=accession,
                    filed=row["filed"],
                    originalIndex=f"{base}/{folder}/{accession}-index.htm",
                    sessionOpen=start.isoformat(),
                    sessionClose=end.isoformat(),
                    status="AWAITING_ORIGINAL_AND_SECURITY_MAPPING",
                    executionAuthority="NONE",
                )
            )
    if dict(reasons) != intake["counts"] or len(seen) != intake["rows"]:
        raise ValueError("Census mismatch")
    raw = json.dumps(
        sorted(queue, key=lambda x: (x["sessionOpen"], x["issuerCik"], x["accession"])),
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    out = directory / f"filing-review-{sha256(raw).hexdigest()}.json"
    out.write_bytes(raw)
    print(f"{len(queue)} review candidates from {len(seen)} rows; {out}")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    build(p.parse_args().directory)
