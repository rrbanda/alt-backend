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
