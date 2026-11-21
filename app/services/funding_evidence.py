"""AR-004: tie a verified cash ledger to account cash before sizing.

Inputs must come from trusted ingestion: a reconciled USD opening balance
with no unsettled items, complete effective cash movements since then and an
account-bound cash observation at the end. A provider account read alone is
not that baseline. No publication of risk snapshots or authority to trade.
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext


@dataclass(frozen=True)
class Movement:
    account: str
    ref: str
    booked: datetime
    settled: datetime | None
    usd: Decimal


def cash_tieout(
    *,
    account,
    opening,
    baseline_at,
    observed_at,
    observed_cash,
    movements,
    baseline_ref,
    coverage_ref,
    all_movements_reconciled,
    no_opening_unsettled,
):
    if (
        not account
        or not baseline_ref
        or not coverage_ref
        or all_movements_reconciled is not True
        or no_opening_unsettled is not True
    ):
        raise ValueError("INCOMPLETE_CASH_LEDGER")

    def money(v):
        return (
            isinstance(v, Decimal)
            and v.is_finite()
            and v.adjusted() < 20
            and v.as_tuple().exponent >= -18
        )

    if (
        baseline_at.utcoffset() is None
        or observed_at.utcoffset() is None
        or observed_at < baseline_at
        or not money(opening)
        or opening < 0
        or not money(observed_cash)
    ):
        raise ValueError("INVALID_CASH_BASELINE")
    seen = {}
    with localcontext() as ctx:
        ctx.prec = 80
        booked = available = opening
        for x in movements:
            if (
                x.account != account
                or not x.ref
                or not money(x.usd)
                or x.booked.utcoffset() is None
                or not baseline_at < x.booked <= observed_at
                or (
                    x.settled is not None
                    and (x.settled.utcoffset() is None or x.settled < x.booked)
                )
            ):
                raise ValueError("CASH_MOVEMENT_MISMATCH")
            if x.ref in seen:
                if seen[x.ref] != x:
                    raise ValueError("CASH_CORRECTION_REQUIRES_REVIEW")
                continue
            seen[x.ref] = x
            booked += x.usd
            if x.usd <= 0 or (x.settled is not None and x.settled <= observed_at):
                available += x.usd
        if booked != observed_cash:
            raise ValueError("BROKER_CASH_TIEOUT_FAILED")
        if available < 0:
            raise ValueError("CASH_DEFICIT")
        return available


def account_blockers(row):
    codes = ["SETTLED_CASH_UNCONFIRMED", "EXPOSURE_AND_REGIME_UNQUALIFIED"]
    if row.get("status") != "ACTIVE" or any(
        row.get(k) is not False
        for k in ("trading_blocked", "account_blocked", "trade_suspended_by_user")
    ):
        codes.append("ACCOUNT_PERMISSION_UNCONFIRMED")
    return codes
