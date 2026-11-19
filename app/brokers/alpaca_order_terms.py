"""AR-002: representability of signed stop-only limit entries, before any broker I/O.

Alpaca order-class selection:
  OTO  (one-triggers-other) — single time_in_force field applies to BOTH parent and
       child.  DAY entry + GTC stop is structurally impossible with OTO.
  BRACKET — time_in_force governs the entry leg only; stop-loss and take-profit
       children are always GTC regardless of the parent TIF.  Alpaca docs confirm
       this.  Switching to bracket resolves the TIF conflict.

After a partial DAY entry fill, Alpaca sizes the bracket stop-loss child to the
filled quantity automatically.  The reconciliation path in fill_evidence checks the
child quantity against the confirmed fill quantity.

Submission is still gated by E04_PAPER_OBSERVATION_REQUIRED until at least one
round-trip through a real paper account has been observed and recorded.
"""

from dataclasses import dataclass
from decimal import Decimal

# Bracket order class is the submission vehicle.  OTO is disqualified.
ORDER_CLASS = "bracket"
ENTRY_TIF = "DAY"
STOP_TIF = "GTC"


@dataclass(frozen=True)
class OrderTerms:
    entry_tif: str
    stop_tif: str
    units: Decimal
    limit_usd: Decimal
    stop_usd: Decimal


def vetoes(terms: OrderTerms) -> list[str]:
    """Return reasons why these terms cannot be submitted.  Empty list means ok."""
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


def lifetime_vetoes(entry_tif: str, stop_tif: str) -> list[str]:
    """
    Policy check only.  Bracket order class makes independent TIF supported:
    entry_tif drives the parent; stop_tif is always GTC for the bracket child.
    """
    reasons = []
    if entry_tif != ENTRY_TIF or stop_tif != STOP_TIF:
        reasons.append("ORDER_LIFETIMES_OUTSIDE_POLICY")
    # ALPACA_OTO_INDEPENDENT_TIF_UNSUPPORTED is removed: bracket order class
    # natively gives DAY entry + GTC stop without a shared TIF field.
    return reasons


def profile_vetoes() -> list[str]:
    """
    Remaining submission-time vetoes for the Alpaca paper adapter.

    TIF conflict: resolved by using order_class='bracket'.
    Partial-fill protection: bracket automatically sizes the GTC stop child
      to the filled quantity after a partial DAY fill, so the stop always
      covers what was bought.  Reconciliation verifies this via fill_evidence.
    E04 gate: blocks actual submission until one full paper round-trip
      (entry → fill → stop active → reconciled) has been observed and recorded
      as E04 evidence.  Remove this veto only when the owner records E04.
    """
    reasons = lifetime_vetoes(ENTRY_TIF, STOP_TIF)
    reasons.append("E04_PAPER_OBSERVATION_REQUIRED")
    return reasons
