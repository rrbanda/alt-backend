"""Generate synthetic, editable research inputs (no expected outputs or real accounts)."""

import json
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo


def household():
    rows = [
        ("401k", "EQUITY", "264180"),
        ("401k", "EQUITY", "13051"),
        ("401k", "BOND", "32781"),
        ("ira", "CASH", "95000"),
        ("taxable", "EQUITY", "37797"),
        ("taxable", "CASH", "17000"),
    ]
    return dict(
        kind="HOUSEHOLD",
        asOf="2026-05-07T13:31:00Z",
        snapshotRef="example-book",
        mandateRef="custom-70-25-5",
        fundingIra="ira",
        reservedCash="0",
        balances=[dict(account=a, asset=k, value=v) for a, k, v in rows],
        targets={"EQUITY": "0.70", "BOND": "0.25", "CASH": "0.05"},
        menu={"EQUITY": "E", "BOND": "B"},
    )


def trading(constrained=False, p1=False):
    et = ZoneInfo("America/New_York")
    end = date(2026, 5, 6)
    days = []
    while len(days) < 54:
        if end.weekday() < 5 and end != date(2026, 4, 3):
            days.append(end)
        end -= timedelta(days=1)
    bars = []
    for i, day in enumerate(reversed(days)):
        move = max(0, i - 50)
        c = Decimal(100 + move) if p1 else Decimal("78.41") + move
        width = Decimal(1) if p1 else Decimal("1.4025")
        bars.append(
            dict(
                opensAt=datetime.combine(day, datetime.min.time(), et)
                .replace(hour=9, minute=30)
                .isoformat(),
                closesAt=datetime.combine(day, datetime.min.time(), et)
                .replace(hour=16)
                .isoformat(),
                close=str(c),
                high=str(c + width),
                low=str(c - width),
                spyClose=str(200 + min(move, 2)),
                volume=1000000,
            )
        )
    return dict(
        kind="PEAD",
        instrument="REPLAY-A",
        sourceRef="synthetic-session-tape-v1",
        asOf="2026-05-07T13:31:00Z",
        releaseAt="2026-05-04T12:00:00Z",
        actual="1.20",
        consensus=[
            dict(at="2026-05-01T20:05:00Z", value="1.00"),
            dict(at="2026-05-05T21:00:00Z", value="1.18"),
        ],
        priorSurprises=[
            dict(at=d + "T12:00:00Z", value=v)
            for d, v in zip(
                ["2025-05-02", "2025-08-01", "2025-11-03", "2026-02-02"],
                ["-0.10", "0", "0", "0.10"],
            )
        ],
        bars=bars,
        marketCapAtRelease="2000000000",
        nextOpenAt="2026-05-07T13:30:00Z",
        nextCloseAt="2026-05-07T20:00:00Z",
        openingPrice="104" if p1 else "82",
        ask="104" if p1 else "82",
        quoteAt="2026-05-07T13:31:00Z",
        book=dict(
            ref="restricted" if constrained else "funded",
            at="2026-05-07T13:31:00Z",
            equity="101000" if p1 else "72000",
            settledUnreservedCash="50000",
            riskFraction="0.0025" if p1 else "0.005",
            householdEquity="110000" if p1 else "100000",
            sectorCapFraction="0.25",
            sectorHeld="22000" if constrained else "0",
            sectorBuyReserved="1339.40" if constrained else "0",
            roundTripFeeReserveUsd="2" if p1 else "0",
        ),
    )


if __name__ == "__main__":
    print(
        json.dumps(
            {
                "h1": household,
                "t1": trading,
                "t2": lambda: trading(True),
                "p1": lambda: trading(p1=True),
            }[sys.argv[1]](),
            indent=2,
        )
    )
