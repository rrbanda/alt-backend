"""AR-002/003/004: economic terms are independent of venue and trading mode."""

from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal, localcontext

D = Decimal


@dataclass(frozen=True)
class ProtectedEntry:
    limit: D
    stop: D
    entry_tif: str = "DAY"
    stop_tif: str = "GTC"

    def __post_init__(self):
        if (
            not self.limit.is_finite()
            or not self.stop.is_finite()
            or not 0 < self.stop < self.limit
            or (self.entry_tif, self.stop_tif) != ("DAY", "GTC")
        ):
            raise ValueError("Invalid protected entry")


def bounded_entry(close, atr, *, gap, multiple, tick):
    """Round *inward* to actual price increments, including non-power-of-ten ticks."""
    if (
        not all(v.is_finite() for v in (close, atr, gap, multiple, tick))
        or min(close, atr, multiple, tick) <= 0
        or gap < 0
    ):
        raise ValueError("Invalid reference inputs")
    with localcontext() as ctx:
        ctx.prec = 90

        def floor_tick(value):
            return (value / tick).to_integral_value(rounding=ROUND_FLOOR) * tick

        return ProtectedEntry(floor_tick(close * (1 + gap)), floor_tick(close - multiple * atr))


def within_bounds(entry, opened, bid, ask):
    return (
        all(p.is_finite() for p in (opened, bid, ask))
        and entry.stop < opened <= entry.limit
        and entry.stop < bid <= ask <= entry.limit
    )


def size_limits(entry, *, cash, sector, risk, fees, heat=None):
    """Headroom is net of outstanding commitments, in USD; unknown is never zero."""
    if (
        not all(
            v.is_finite() for v in [cash, sector, risk, fees, *([heat] if heat is not None else [])]
        )
        or fees < 0
    ):
        raise ValueError("Invalid capacity input")
    with localcontext() as ctx:
        ctx.prec = 90
        capacities = {
            "STOP_RISK": (risk - fees, entry.limit - entry.stop),
            "SECTOR": (sector, entry.limit),
            "SETTLED_CASH": (cash - fees, entry.limit),
        }
        if heat is not None:
            capacities["PORTFOLIO_HEAT"] = (heat - fees, entry.limit - entry.stop)
        return {name: int(max(n, D(0)) / unit) for name, (n, unit) in capacities.items()}


@dataclass(frozen=True)
class ExitDecision:
    reason: str
    units: Decimal


def decide_exit(
    *, owned, other_sell_units, stop_triggered, session_number, at_close, hold_sessions=20
):
    """Compute exit need, then free units; does not issue a competing sell."""
    if owned is None or other_sell_units is None:
        return ExitDecision("OWNERSHIP_OR_SELLS_UNKNOWN", D(0))
    if (
        not all(v.is_finite() for v in (owned, other_sell_units))
        or min(owned, other_sell_units) < 0
        or other_sell_units > owned
    ):
        return ExitDecision("CONFLICTING_OWNERSHIP", D(0))
    if owned == 0:
        return ExitDecision("FLAT", D(0))
    if session_number < 1:
        return ExitDecision("INVALID_SESSION", D(0))
    if not stop_triggered and session_number > hold_sessions:
        return ExitDecision("OVERDUE_REVIEW", D(0))
    reason = (
        "STOP"
        if stop_triggered
        else "SESSION_20"
        if session_number == hold_sessions and at_close
        else "HOLD"
    )
    if reason == "HOLD":
        return ExitDecision(reason, D(0))
    free = owned - other_sell_units
    return ExitDecision(reason if free else "COMPETING_SELL", free)


def placement_blocks(*, strategy_qualified, grant_valid, account_verified, broker_vetoes):
    """Same gate in each environment; qualification evidence must be mode-specific."""
    return list(
        dict.fromkeys(
            [
                *(() if strategy_qualified else ("STRATEGY_NOT_QUALIFIED",)),
                *(() if grant_valid else ("EXECUTION_AUTHORITY_REQUIRED",)),
                *(() if account_verified else ("VERIFIED_FUNDED_CAPACITY_REQUIRED",)),
                *broker_vetoes,
            ]
        )
    )
