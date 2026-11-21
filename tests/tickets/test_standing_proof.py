from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from app.services.standing_grant import validation_chain


def test_only_chronological_scoped_protection_then_fresh_reconciled_close_promotes():
    now = datetime.now(UTC)
    a, t, s = (str(uuid4()) for _ in range(3))
    probe = dict(ticket="probe", grant_id="grant", client_id="cid", terms=dict(native="paper-test"))

    def order(role, oid, side, qty, state):
        return dict(
            role=role,
            native=oid,
            client="cid" if side == "buy" else oid,
            side=side,
            qty="1",
            filled=qty,
            state=state,
        )

    proof = dict(
        source="ALPACA_REST_ACTIVITY_V1",
        ticket="probe",
        grant="grant",
        account="paper-test",
        parent=a,
        client="cid",
        originalChildren=[t, s],
        openIds=[t, s],
        orders=[
            order("entry", a, "buy", "1", "filled"),
            order("target", t, "sell", "0", "new"),
            order("stop", s, "sell", "0", "new"),
        ],
        sampledAt=(now - timedelta(seconds=3)).isoformat(),
    )
    protected = dict(
        state="PROTECTED",
        owned="1",
        covered="1",
        executions={"buy": "first"},
        nativeIds=[a, t, s],
        brokerProof=proof,
    )
    closed = deepcopy(protected)
    closed.update(
        state="CLOSED_RECONCILED",
        owned="0",
        covered="0",
        executions={"buy": "first", "sell": "second"},
        feesUsd="0.03",
        grossUsd="2",
        realizedNetUsd="1.97",
        feeEvidenceRef="fee-source",
    )
    closed["brokerProof"].update(openIds=[], sampledAt=now.isoformat())
    closed["brokerProof"]["orders"][1].update(filled="1", state="filled")
    closed["brokerProof"]["orders"][2]["state"] = "canceled"
    assert validation_chain(probe, [protected, closed], now)
    for sequence in (
        [closed],
        [closed, protected],
        [protected, closed, {"state": "EXIT_PENDING"}],
        [protected, closed | {"feeEvidenceRef": None}],
        [protected, closed | {"executions": {"sell": "second"}}],
    ):
        with pytest.raises(ValueError):
            validation_chain(probe, sequence, now)
    bad = deepcopy(closed)
    bad["brokerProof"]["client"] = "other-client"
    with pytest.raises(ValueError):
        validation_chain(probe, [protected, bad], now)
    with pytest.raises(ValueError):
        validation_chain(probe, [protected, closed], now + timedelta(minutes=1))
