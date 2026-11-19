"""Broker port (protocol) — WP06."""

from __future__ import annotations

from decimal import Decimal
from typing import Protocol, runtime_checkable


@runtime_checkable
class BrokerPort(Protocol):
    def submit_order(
        self,
        leg_id: str,
        instrument_id: str,
        side: str,
        quantity: Decimal,
        limit_price: Decimal,
    ) -> str:
        """Returns broker_ref. Raises on failure."""
        ...

    def get_order_status(self, broker_ref: str) -> dict:
        """Returns dict with status, filled_quantity, avg_price."""
        ...

    def get_fills(self, broker_ref: str) -> list[dict]:
        """Returns list of fill events."""
        ...
