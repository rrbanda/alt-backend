from copy import deepcopy

import pytest

from app.research.decisions import digest
from app.services.auto_ranked_pilot import terminal_incident_basis


@pytest.mark.parametrize(
    "fault", [None, "cash", "fill", "partition", "pending", "child", "gross", "account"]
)
def test_compare_incidents_to_verified_terminal_partition(fault):
    legacy = dict(
        smoke="smoke",
        parent="parent",
        target="tp",
        stop="sl",
        account="fixture",
        buyExecutions={"b": "buy"},
    )
    ledger = dict(
        native="fixture",
        basis="RECONCILED_PAPER_LEDGER",
        cashUsd="1001",
        fills={"b": "buy", "s": "sell"},
        trades={"smoke": {"grossUsd": "1", "exitSession": "2026-11-25"}},
    )
    flat = dict(
        state="FLAT",
        parent="parent",
        brokerStatus="filled",
        owned="0",
        bought="1",
        cashTied=True,
        cashBasis="ACCOUNT_WIDE_VERIFIED_OWNERSHIP_PARTITION",
        bookedCash="1001",
        partitionDigest=digest(ledger),
        gross="1",
        executions=deepcopy(ledger["fills"]),
        legs=[["tp", "limit", "canceled"], ["sl", "stop", "filled"]],
        checkedChildren=["sl", "tp"],
    )
    if fault == "cash":
        flat["bookedCash"] = "999"
    if fault == "fill":
        flat["executions"]["s"] = "foreign"
    if fault == "partition":
        flat["partitionDigest"] = "different"
    if fault == "pending":
        flat["state"] = "PENDING"
    if fault == "child":
        flat["legs"][0][0] = "other"
    if fault == "gross":
        flat["gross"] = "0"
    if fault == "account":
        legacy["account"] = "other"
    args = (legacy, "READ:" + digest(flat), flat, digest(ledger), ledger)
    if fault:
        with pytest.raises(ValueError, match="BASIS_UNVERIFIED"):
            terminal_incident_basis(*args)
    else:
        assert terminal_incident_basis(*args) == flat
