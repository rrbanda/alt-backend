"""Build a development bundle from an operator-authorized point-in-time export."""

import argparse
from datetime import date
from hashlib import sha256
from pathlib import Path

from app.research.membership import Universe
from app.research.sec_portfolio import Bundle
from app.research.sec_universe import EXCLUDED_ACCESSIONS


def prepare(tape, membership, start, end, archive):
    raw = membership.read_bytes()
    universe = Universe.model_validate_json(raw)
    bundle = Bundle.model_validate_json(tape.read_bytes())
    if start > end or bundle.sessions[0] < start or bundle.sessions[-1] > end:
        raise ValueError("Calendar must fit within outcome window")
    excluded = 0
    verified = []
    for market in bundle.markets:
        f = market.filing
        if f.accession in EXCLUDED_ACCESSIONS:
            excluded += 1
            continue
        if not start <= f.filed <= end or universe.at(f.cik, f.filed) != f.symbol:
            raise ValueError("Issuer/security not verified on filing date")
        rows = [r for r in universe.intervals if r.cik == f.cik and r.start <= f.filed <= r.through]
        (r,) = rows
        verified.append(
            market.model_copy(
                update=dict(
                    memberFrom=r.start, memberThrough=r.through, mappingSource=universe.sourceRef
                )
            )
        )
    if not verified:
        raise ValueError("No non-pilot filings in supplied window")
    data = bundle.model_copy(
        update={
            "markets": verified,
            "universeSource": universe.sourceRef + ":" + sha256(raw).hexdigest(),
        }
    )
    content = data.model_dump_json().encode()
    digest = sha256(content).hexdigest()
    archive.mkdir(parents=True, exist_ok=True)
    out = archive / (digest + ".json")
    try:
        with out.open("xb") as f:
            f.write(content)
    except FileExistsError:
        if sha256(out.read_bytes()).hexdigest() != digest:
            raise ValueError("Archive digest collision or corruption")
    return digest, excluded


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("tape", "membership", "archive"):
        parser.add_argument("--" + key, type=Path, required=True)
    for key in ("start", "end"):
        parser.add_argument("--" + key, type=date.fromisoformat, required=True)
    args = parser.parse_args()
    digest, excluded = prepare(args.tape, args.membership, args.start, args.end, args.archive)
    print(f"datasetDigest={digest} excludedPilotEvents={excluded}")
