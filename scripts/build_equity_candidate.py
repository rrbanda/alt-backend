"""Build a private content-addressed candidate from the immutable GET-only exhibit."""

import argparse
from pathlib import Path

from app.research.decisions import digest
from app.services.equity_candidate import build, private_json
from scripts.paper_funding_history import save_evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "source-sha256", "scope", "desk", "output"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--posting-evidence", help="Reviewed effective times keyed by activity ID")
    a = parser.parse_args()
    bundle, sha = private_json(a.source)
    if sha != a.source_sha256:
        raise ValueError("ORIGINAL_EVIDENCE_CHANGED")
    candidate = build(
        bundle,
        sha,
        a.scope,
        a.desk,
        private_json(a.posting_evidence)[0] if a.posting_evidence else {},
    )
    stored = save_evidence(candidate, Path(a.output))
    print(
        "CANDIDATE_ONLY",
        digest(candidate),
        "file-sha256",
        stored,
        "blockers",
        candidate["blockers"],
    )


if __name__ == "__main__":
    main()
