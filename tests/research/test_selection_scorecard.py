from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as NS

import pytest
from app.services import strategy_agent as agent
from app.research.decisions import digest
from scripts.selection_scorecard import score, differences


@pytest.mark.parametrize("fault", ["ok", "late_news", "no_clock", "tampered", "missing"])
async def test_selection_arms_do_not_share_an_earlier_entry_quote(fault):
    t = datetime(2026, 11, 20, 16, 56, tzinfo=UTC)
    after = lambda s: t + timedelta(seconds=s)
    run = NS(
        id="run",
        slot=t,
        baseline=dict(
            observationKind="ON_DEMAND", baselineDecisionAt=t.isoformat(), asOf=t.isoformat()
        ),
    )
    item = dict(
        signalId="base",
        state="CONFIRMED",
        symbol="EX",
        expiresAt=after(9).isoformat(),
        evidence=dict(ask="10"),
    )
    sid = digest(["run", "base"])
    evidence = [dict(ref="article:1", observedAt=t.isoformat())]
    p = agent.make_packet("run", sid, t, after(9), evidence, "model")
    e = NS(
        run="run",
        signal=sid,
        id=p["evaluationId"],
        packet=p,
        expires=after(9),
        news_ready_at=after(3),
        claimed=True,
        claimed_at=after(4),
        decided_at=after(6),
        status="ACCEPTED",
        reason="ISSUER_EVENT_SUPPORTED",
        finding=dict(verdict="SUPPORTED", evidenceRefs=["article:1"]),
        news_review=dict(outcome="NEWS_ELIGIBLE", eligible=1),
    )
    if fault == "late_news":
        e.news_ready_at = after(9)
        e.status = "EXPIRED"
    if fault == "no_clock":
        e.news_ready_at = None
    if fault == "tampered":
        p["packetDigest"] = "bad"

    async def quotes(sym, start, end):
        return (
            [(after(x), D("9.2"), D(price)) for x, price in [(1, "9.3"), (4, "9.5"), (7, "9.7")]]
            if start == t
            else [(start, D("10"), D("10.1"))]
        )

    row = await score(run, item, None if fault == "missing" else e, after(950), read=quotes)
    a, b, c = (row["arms"][k] for k in "ABC")
    assert a["netUsd"] == "0.66"
    if fault == "ok":
        assert (b["netUsd"], c["netUsd"]) == ("0.46", "0.26")
        assert differences([row])["C-B"]["resolvedOnlyNetDifferenceUsd"] == "-0.20"
    elif fault == "late_news":
        assert b["selection"] == "PASS"
    else:
        assert b["netUsd"] is None
    if fault in {"missing", "tampered"}:
        assert c["netUsd"] is None
