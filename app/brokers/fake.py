"""
Fake broker adapter — WP06 testing.

Records calls for assertion in tests.
Real alpaca.py and ibkr.py stay out until E04/E05 are obtained.
"""

from __future__ import annotations

from decimal import Decimal


class FakeBroker:
    """In-memory broker for integration tests. Thread-unsafe by design — test-only."""

    def __init__(self, response: dict | None = None) -> None:
        self.calls: list[dict] = []
        self._response = response or {
            "status": "FILLED",
            "filled_quantity": "0",
            "avg_price": "0",
        }

    def submit_order(
        self,
        leg_id: str,
        instrument_id: str,
        side: str,
        quantity: Decimal,
        limit_price: Decimal,
    ) -> str:
        self.calls.append({
            "action": "submit_order",
            "leg_id": leg_id,
            "instrument_id": instrument_id,
            "side": side,
            "quantity": str(quantity),
            "limit_price": str(limit_price),
        })
        return f"fake-ref-{len(self.calls)}"

    def get_order_status(self, broker_ref: str) -> dict:
        self.calls.append({"action": "get_order_status", "broker_ref": broker_ref})
        return self._response

    def get_fills(self, broker_ref: str) -> list[dict]:
        self.calls.append({"action": "get_fills", "broker_ref": broker_ref})
        return []
