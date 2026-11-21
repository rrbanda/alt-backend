from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.research.decisions import digest
from app.services.strategy_agent import make_packet
from scripts.strategy_forward_evidence import modeled, traced


def test_citations_timing_and_identity_are_independent_proof_requirements():
    t = datetime(2026, 11, 20, 15, tzinfo=UTC)
    expiry = t + timedelta(seconds=9)
    run = SimpleNamespace(
        id="run",
        baseline=dict(
            asOf=t.isoformat(), baselineDecisionAt=t.isoformat(), observationKind="ON_DEMAND"
        ),
    )
    item = dict(state="CONFIRMED", signalId="base", expiresAt=expiry.isoformat())
    sid = digest([run.id, "base"])
    packet = make_packet(
        run.id,
        sid,
        t,
        expiry,
        [dict(ref="real-ref", excerpt="sample", observedAt=t.isoformat())],
        "test",
    )
    e = SimpleNamespace(
        run=run.id,
        signal=sid,
        id=packet["evaluationId"],
        packet=packet,
        claimed=True,
        finding=dict(verdict="SUPPORTED", evidenceRefs=["real-ref"]),
        decided_at=t + timedelta(seconds=2),
        expires=expiry,
        status="ACCEPTED",
    )
    assert traced(run, item, e)
    e.decided_at = expiry
    assert not traced(run, item, e)
    e.decided_at = t + timedelta(seconds=2)
    e.finding["evidenceRefs"] = ["wrong-ref"]
    assert not traced(run, item, e)
    e.finding["evidenceRefs"] = ["real-ref"]
    packet["modelVersion"] = "different"
    assert not traced(run, item, e)


def test_paired_audit_rejects_gross_reported_as_net_and_missing_as_zero():
    t = datetime(2026, 11, 20, 15, tzinfo=UTC)
    h = t + timedelta(minutes=15)
    expiry = t + timedelta(seconds=8)
    a = dict(
        state="MODELED_CLOSED",
        entryAt=(t + timedelta(seconds=1)).isoformat(),
        exitAt=h.isoformat(),
        entryAsk="99.99",
        entryUsd="100",
        exitBid="101",
        exitUsd="100.99",
        roundTripFeesUsd="0.02",
        netPnlUsd="0.97",
    )
    assert modeled(a, t, expiry, h, Decimal(100)) == Decimal(".97")
    with pytest.raises(ValueError):
        modeled(a | {"netPnlUsd": "0.99"}, t, expiry, h, Decimal(100))
    assert modeled({"state": "ENTRY_QUOTES_UNAVAILABLE"}, t, expiry, h, Decimal(100)) is None
    assert modeled({"state": "NOT_SELECTED"}, t, expiry, h, Decimal(100)) == 0
