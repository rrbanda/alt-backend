"""AR-006: reproducible development disposition; never reads registered holdouts."""

import json
from hashlib import sha256
from pathlib import Path

from app.research.citrix_case import ROOT
from app.research.qualification_metrics import closed_trade_gates
from app.research.sec_quarter_carry import SHARED, pinned

CARRY = "ca9c12a433f008b0753049a98d794a5d7a2c2771e35ea896d5dbd3240b20dde7"


def build(root: Path):
    shared = pinned(root / "shared-20220705" / (SHARED + ".receipt.json"), SHARED)
    quarter = pinned(root / f"quarter-carry-{CARRY}.json", CARRY)
    if SHARED not in quarter["inputs"] or quarter["scope"] != "DEVELOPMENT_ONLY":
        raise ValueError("Unrelated quarter and cohort")
    closed = [
        r
        for r in shared["legs"].values()
        if r["state"] in {"SIMULATED_STOP_EXIT", "SIMULATED_AUCTION_EXIT"}
        and r["netPnlUsd"] is not None
    ]
    # Only count is observable at this sample size. Do not turn two selected
    # closed positions into a meaningful win rate, Sharpe, or relative return.
    gates = closed_trade_gates(closed, "DEVELOPMENT")
    missing = [
        "MISSING_MARKED_EQUITY_CURVE",
        "BENCHMARK_RELATIVE_RESULT_UNKNOWN",
        "UNRESOLVED_POSITION",
        "ORIGINAL_AND_SECURITY_REVIEW_INCOMPLETE",
        "NO_WALK_FORWARD_OR_APPROVED_HOLDOUT_RESULT",
    ]
    report = dict(
        phase="DEVELOPMENT",
        inputs=[CARRY, SHARED],
        source=quarter["summary"],
        gates=gates,
        disposition="INSUFFICIENT_DATA",
        strategyStatus="RESEARCH_ONLY",
        blockers=missing,
        executionAuthority="NONE",
    )
    raw = json.dumps(report, sort_keys=True, indent=2).encode()
    path = root / f"development-verdict-{sha256(raw).hexdigest()}.json"
    path.write_bytes(raw)
    print(path, [(g["name"], g["status"]) for g in gates])


if __name__ == "__main__":
    build(ROOT)
