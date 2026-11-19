"""A submitted instruction is a frozen limit parent with an attached stop."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol


@dataclass(frozen=True)
class LimitWithStop:
    leg_id: str
    scope: str
    account_id: str
    broker_account_ref: str
    instrument_id: str
    side: str
    quantity: Decimal
    limit_price: Decimal
    stop_price: Decimal
    entry_tif: str
    stop_tif: str
    manifest_digest: str


class BrokerPort(Protocol):
    def submit_order(self, order: LimitWithStop) -> str:
        """Return acknowledgment reference; never implies execution or protection."""
        ...
