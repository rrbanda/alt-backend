"""AR-002: representability of signed stop-only limit entries, before any broker I/O."""

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class OrderTerms:
    entry_tif: str
    stop_tif: str
    units: Decimal
    limit_usd: Decimal
    stop_usd: Decimal


def vetoes(terms: OrderTerms) -> list[str]:
    reasons = lifetime_vetoes(terms.entry_tif, terms.stop_tif)
    if (
        not terms.units.is_finite()
        or terms.units <= 0
        or terms.units != terms.units.to_integral_value()
    ):
        reasons.append("WHOLE_LONG_UNITS_REQUIRED")
    if (
        not all(p.is_finite() for p in (terms.stop_usd, terms.limit_usd))
        or not 0 < terms.stop_usd < terms.limit_usd
    ):
        reasons.append("INVALID_LIMIT_STOP_TERMS")
    return reasons


def lifetime_vetoes(entry_tif, stop_tif):
    reasons = []
    if entry_tif != "DAY" or stop_tif != "GTC":
        reasons.append("ORDER_LIFETIMES_OUTSIDE_POLICY")
    if entry_tif != stop_tif:
        reasons.append("ALPACA_OTO_INDEPENDENT_TIF_UNSUPPORTED")
    return reasons


def profile_vetoes():
    # Alpaca OTO exposes just one time_in_force for parent and child.
    return [*lifetime_vetoes("DAY", "GTC"), "PARTIAL_FILL_PROTECTION_UNQUALIFIED"]
