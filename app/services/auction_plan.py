"""AR-002/003 P5: choose one step from an independently reconciled Alpaca book."""

from dataclasses import dataclass
from decimal import Decimal

from app.services.timed_exit_review import reviewed_remainder


@dataclass(frozen=True)
class Step:
    action: str
    stop_id: str | None = None
    units: int = 0


def choose(*, parent_status, filled, owned, stops, open_sells, cancel_claims, close_claimed):
    """No write is authorized here. open_sells must include every live sell for the asset."""
    if close_claimed:
        return Step("LOOKUP_CLS")
    if parent_status not in {"filled", "canceled", "expired"}:
        return Step("ENTRY_NOT_TERMINAL")
    status, n = reviewed_remainder(filled=filled, owned=owned, stops=stops, open_sells=open_sells)
    if status not in {"EXIT_STOP_NOT_TERMINAL", "EXIT_REMAINDER_VERIFIED", "EXIT_FLAT"}:
        return Step(status)
    by_id = {native: (state, requested, executed) for native, state, requested, executed in stops}
    if not cancel_claims <= by_id.keys():
        return Step("CANCEL_HISTORY_CONFLICT")
    # Check ALL lots before canceling even one. An already elected stop
    # takes priority. Ambiguous acknowledgments never renew a write claim.
    if any(by_id[i][0] not in {"filled", "canceled"} or i in open_sells for i in cancel_claims):
        return Step("LOOKUP_CANCEL")
    if any(state == "canceled" and i not in cancel_claims for i, (state, _, _) in by_id.items()):
        return Step("UNATTRIBUTED_CANCEL")
    if status == "EXIT_FLAT":
        return Step("FLAT")
    if status == "EXIT_REMAINDER_VERIFIED":
        return Step("SUBMIT_CLS", units=n)
    if (
        set(open_sells) != {i for i, (state, _, _) in by_id.items() if state == "new"}
        or any(
            state not in {"new", "filled", "canceled"}
            or (state == "new" and executed != Decimal(0))
            for state, _, executed in by_id.values()
        )
        or not open_sells
    ):
        return Step("STOP_STATE_UNCERTAIN")
    return Step("CANCEL_STOP", stop_id=min(open_sells))
