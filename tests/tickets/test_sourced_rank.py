from datetime import datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from app.research import alt_mom as m
from app.services import momentum_morning as morning
from app.services import standing_grant as grant
from app.services import standing_swing as swing
from tests.research.test_alt_mom import batch
from tests.tickets.fee_fixture import fixture_card


@pytest.mark.parametrize("first", ["missing", "expired"])
def test_unknown_first_rank_cannot_block_verified_second_rank(first):
    b = batch()
    scan = m.scan(b)
    pub = SimpleNamespace(
        selections=[
            dict(signalId=r["signalId"], instrumentId=r["assetId"], symbol=r["ticker"])
            for r in scan["ranked"]
        ],
        evidence={r["signalId"]: dict(snapshotId=scan["sourceDigest"]) for r in scan["ranked"]},
    )
    now = datetime(2026, 11, 23, 9, 45, 2, tzinfo=m.ET)
    issued = grant.policy("scope", "desk", "paper-native", now, True)
    term = dict(
        sector="TECH",
        sectorRef="fixture:dated-sector",
        feeRef="fixture:bound",
        **fixture_card(),
        tickUsd=".01",
        validUntil=(now + timedelta(seconds=30)).isoformat(),
    )
    first_asset, second_asset = (r["assetId"] for r in scan["ranked"])
    evidence = {
        first_asset: {"skip": "FEE_SOURCE_UNAVAILABLE"}
        if first == "missing"
        else term | dict(validUntil=now.isoformat()),
        second_asset: term,
    }
    body = swing.compile_rank(b, pub, None, issued, now, evidence)
    r = body["ranked"][1]
    q = m.OpeningQuote(
        assetId=second_asset,
        asOf=now,
        receivedAt=now,
        validUntil=now + timedelta(seconds=5),
        bid=D(r["limit"]) - D(".01"),
        ask=r["limit"],
        tick=".01",
        feeBound=r["fee"],
        sector="TECH",
        sourceRef="fixture",
    )
    book = m.OpeningBook(
        startingEquity="25000",
        equity="25000",
        priorCloseEquity="25000",
        peakEquity="25000",
        drawdownLatched=False,
        availableSettledCash="25000",
        openStopRisk="0",
        occupiedAssets=(),
        sectorExposure={"TECH": "0"},
        sourceRef="fixture:book",
    )
    rows = morning.bounded(body, b, [q], book, now, charge_fees_to_risk=True)
    assert rows[0]["units"] == 0 and rows[0]["reason"] in {
        "FEE_SOURCE_UNAVAILABLE",
        "INSTRUMENT_TERMS_EXPIRED",
    }
    assert (
        rows[1]["rank"] == 2
        and rows[1]["units"] > 0
        and rows[1]["underwriting"]["feeRef"] == term["feeRef"]
    )
    assert 0 < D(rows[1]["limit"]) * rows[1]["units"] + D(rows[1]["fee"]) <= 5000
