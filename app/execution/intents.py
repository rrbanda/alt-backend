"""Order intents — pure data, no broker dependency.

The strategy produces intents; the executor processes them.
Intents are broker-agnostic: they describe WHAT to do, not HOW.
"""
from __future__ import annotations
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Optional


@dataclass(frozen=True)
class BuyIntent:
    """Entry order intent from strategy."""
    symbol: str
    quantity: int
    limit_price: Decimal          # used for limit orders; ignored for market orders
    client_order_id: str          # deterministic SHA256 ID, persisted before submit
    order_type: str = "limit"     # "limit" or "market"
    # Bracket order legs — when both are set, submitted as bracket (entry+stop+target in one)
    stop_price: Optional[Decimal] = None
    take_profit_price: Optional[Decimal] = None


@dataclass(frozen=True)
class StopIntent:
    """Protective stop order intent."""
    symbol: str
    quantity: int
    stop_price: Decimal
    client_order_id: str
    oca_group: Optional[str] = None


@dataclass(frozen=True)
class ExitIntent:
    """Market exit order intent (EOD liquidation or emergency)."""
    symbol: str
    quantity: int
    client_order_id: str


@dataclass(frozen=True)
class TargetIntent:
    """Profit-target limit sell order intent."""
    symbol: str
    quantity: int
    limit_price: Decimal
    client_order_id: str
    oca_group: Optional[str] = None


@dataclass(frozen=True)
class SubmittedOrder:
    """Result of submitting an intent to the broker."""
    broker_order_id: str
    client_order_id: str
    status: str            # "new", "accepted", etc.
    # Bracket order leg IDs — set when entry was submitted with order_class=bracket
    stop_broker_id: str = ""
    target_broker_id: str = ""


@dataclass(frozen=True)
class OrderState:
    """Current broker state of an order."""
    broker_order_id: str
    client_order_id: str
    status: str            # "new", "filled", "canceled", "partially_filled", etc.
    filled_qty: int
    avg_price: Optional[Decimal]
    planned_qty: int = 0   # original ordered quantity (needed for stop coverage checks)


@dataclass(frozen=True)
class AccountState:
    """Account equity and cash snapshot."""
    id: str
    account_number: str
    equity: Decimal
    cash: Decimal
    buying_power: Decimal = Decimal("0")


@dataclass(frozen=True)
class SessionSchedule:
    """Exchange session open/close times in UTC."""
    session_date: date
    open_utc: datetime
    close_utc: datetime
