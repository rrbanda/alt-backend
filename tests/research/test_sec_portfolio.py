from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from app.research.sec_portfolio import Bundle, replay


def sample():
    start = date(2024, 5, 1)
    days = []
    while len(days) < 37:
        if start.weekday() < 5 and start not in {date(2024, 5, 27), date(2024, 6, 19)}:
            days.append(start)
        start += timedelta(days=1)
    warm = [dict(session=d, high="101", low="99", close="100") for d in days[:16]]
    markets = []
    ticks = []
    for cik in ["0000000002", "0000000001"]:
        markets.append(
            dict(
                filing=dict(
                    cik=cik,
                    symbol="EX",
                    accession="0000000001-24-000010",
                    filed=days[15],
                    form="10-Q",
                    tag="us-gaap:EarningsPerShareDiluted",
                    unit="USD/shares",
                    quarter="Q1",
                    reportEnd="2024-03-31",
                    facts=[
                        dict(start="2024-01-01", end="2024-03-31", val="2"),
                        dict(start="2023-01-01", end="2023-03-31", val="1"),
                    ],
                ),
                memberFrom="2023-01-01",
                memberThrough="2025-01-01",
                mappingSource="test",
                sector="TECH",
                warmup=warm,
                openUsd="101",
                riskFraction="0.005",
            )
        )
        for d, when, bid, ask, depth, event in [
            (16, "13:31:00", "101", "101.01", 50, "QUOTE"),
            (16, "13:31:01", "101", "101.01", 3, "QUOTE"),
            (17, "13:30:00", "95", "95.01", 1, "QUOTE"),
            (17, "13:31:00", "94", "94.01", 2, "QUOTE"),
        ]:
            ticks.append(
                dict(
                    cik=cik,
                    at=f"{days[d]}T{when}Z",
                    bid=bid,
                    ask=ask,
                    bidUnits=depth,
                    askUnits=depth,
                    event=event,
                )
            )
    return dict(
        kind="COSTED_SEC_PORTFOLIO_V1",
        universeSource="offline",
        tapeSource="offline",
        initialCashUsd="10000",
        feePerOrderUsd="1",
        slippagePerShareUsd="0.01",
        sectorCap="0.05",
        heatCap="0.05",
        sessions=days,
        closesAt={d: f"{d}T20:00:00Z" for d in days},
        markets=markets,
        ticks=ticks,
    )


def test_common_account_partial_fill_gap_stop_costs_and_slot_contention():
    b = sample()
    r = replay(Bundle.model_validate(b))
    # First CIK reserves four shares ($500 sector cap / $102 limit).
    # Buy 3 at 101.02; sell 1 at 94.99 and 2 at 93.99, $2 fees.
    assert len(r["trades"]) == 1 and r["trades"][0]["cik"] == "0000000001"
    assert D(r["netPnlUsd"]) == D("-22.09") and D(r["endingEquityUsd"]) == D("9977.91")
    assert r["reasons"]["CAPACITY"] == r["reasons"]["PARTIAL_ENTRY_REMAINDER_CANCELLED"] == 1
    b["ticks"].reverse()
    assert replay(Bundle.model_validate(b)) == r


def test_missing_exit_is_not_a_profitable_fill():
    b = sample()
    b["ticks"] = [q for q in b["ticks"] if q["bid"] == "101"]
    with pytest.raises(ValueError, match="exit observation"):
        replay(Bundle.model_validate(b))


def test_historical_membership_and_pilot_purge(tmp_path):
    import json
    from hashlib import sha256

    from app.research.sec_universe import EXCLUDED_ACCESSIONS
    from scripts.prepare_costed_portfolio import prepare

    b = sample()
    b["markets"][1]["filing"]["accession"] = sorted(EXCLUDED_ACCESSIONS)[0]
    tape = tmp_path / "tape.json"
    tape.write_text(Bundle.model_validate(b).model_dump_json())
    membership = tmp_path / "members.json"
    period = dict(
        cik="0000000002",
        symbol="EX",
        knownAt="2023-01-01",
        start="2023-01-01",
        through="2025-01-01",
    )
    membership.write_text(json.dumps(dict(sourceRef="fixture", intervals=[period])))
    h, n = prepare(tape, membership, b["sessions"][0], b["sessions"][-1], tmp_path)
    raw = (tmp_path / (h + ".json")).read_bytes()
    assert sha256(raw).hexdigest() == h and n == 1 and len(json.loads(raw)["markets"]) == 1
    membership.write_text(
        json.dumps(dict(sourceRef="fixture", intervals=[period | {"through": "2023-12-31"}]))
    )
    with pytest.raises(ValueError, match="not verified"):
        prepare(tape, membership, b["sessions"][0], b["sessions"][-1], tmp_path)


def test_session20_exit_and_limit_does_not_fill_at_decision():
    b = sample()
    b["ticks"] = [q for q in b["ticks"] if q["bid"] == "101"]
    b["ticks"].append(
        dict(
            cik="0000000001",
            at=f"{b['sessions'][35]}T20:00:00Z",
            bid="110",
            ask="110.01",
            bidUnits=20,
            askUnits=20,
            event="CLOSE",
        )
    )
    r = replay(Bundle.model_validate(b))
    assert r["trades"][0]["reason"] == "SESSION_20"
    assert D(r["netPnlUsd"]) == D("24.91")
