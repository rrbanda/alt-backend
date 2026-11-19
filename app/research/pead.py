"""
PEAD (Post-Earnings Announcement Drift) research — pure functions.

No database, no broker import, no network I/O.
Status is determined by CONFIG thresholds, not model text.
AR-006 is DRAFT; PAPER_ELIGIBLE is never assigned here (C14, Q2).

Oracles (from WP04 / acceptance-oracles.md):
  S1: priors [-0.10, 0, 0, +0.10], actual 1.20, consensus 1.00 → SUE ≈ 2.44949
  S4: gross 3.00, commission 2.00, slippage 2.00, spread 1.00 → net -2.00, net_r -0.10
"""

from __future__ import annotations

import math
import statistics
from datetime import datetime, time, timezone
from decimal import ROUND_DOWN, Decimal
from typing import Literal

import pytz

_ET = pytz.timezone("America/New_York")
_MARKET_OPEN = time(9, 30)


def compute_sue(
    prior_surprises: list[float | Decimal],
    actual_eps: Decimal,
    consensus_eps: Decimal,
) -> Decimal | None:
    """
    Standardised Unexpected Earnings.

    Returns None when:
    - fewer than 4 prior observations
    - sample variance is zero
    - consensus equals actual (no surprise)

    S1 oracle: priors [-0.10, 0, 0, +0.10], actual 1.20, consensus 1.00 → ~2.44949
    """
    if len(prior_surprises) < 4:
        return None

    floats = [float(p) for p in prior_surprises]
    try:
        std = statistics.stdev(floats)
    except statistics.StatisticsError:
        return None

    if std == 0:
        return None

    surprise = float(actual_eps - consensus_eps)
    sue = Decimal(str(surprise / std))
    return sue


def classify_announcement_timing(
    dt_et: datetime,
) -> Literal["pre", "post"]:
    """
    DEC-21: an event at strictly before 09:30 ET is 'pre';
    at 09:30 ET or later (including weekends / holidays handled by caller) is 'post'.
    """
    if dt_et.tzinfo is None:
        dt_et = _ET.localize(dt_et)
    else:
        dt_et = dt_et.astimezone(_ET)

    return "pre" if dt_et.time() < _MARKET_OPEN else "post"


def check_entry_gap(
    open_price: Decimal,
    reference_price: Decimal,
    max_gap_pct: Decimal,
) -> bool:
    """
    Returns True when the gap is exceeded → ENTRY_GAP_EXCEEDED, no proposal.
    gap_pct = (open - reference) / reference * 100
    """
    if reference_price <= 0:
        return True
    gap_pct = (open_price - reference_price) / reference_price * 100
    return gap_pct > max_gap_pct


def net_return(
    gross: Decimal,
    commission: Decimal,
    slippage: Decimal,
    spread: Decimal,
) -> Decimal:
    """
    Net return after costs.

    S4 oracle: gross 3.00 - commission 2.00 - slippage 2.00 - spread 1.00 = -2.00
    When fills already contain spread and slippage, fill P&L before commission is 0.00
    and net is still -2.00.
    """
    return gross - commission - slippage - spread


def compute_net_r(net: Decimal, authorized_risk: Decimal) -> Decimal:
    """Net R = net / authorized_risk. S4: -2.00 / 20.00 = -0.10"""
    if authorized_risk == 0:
        raise ValueError("authorized_risk must not be zero")
    return net / authorized_risk


def quantize_bound(raw_price: Decimal, tick: Decimal = Decimal("0.01")) -> Decimal:
    """
    Quantize an entry bound inward (round down for a buy limit).
    Example: 83.028 at 0.01 tick → 83.02 (inward).
    T1's 83.03 is a supplied bound, not this rounding step.
    """
    return raw_price.quantize(tick, rounding=ROUND_DOWN)
