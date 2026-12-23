"""Fill rules shared by the backtest simulator and (later) the shadow host. Pure.

- **Limit-on-open entry:** fills at the open if open ≤ limit.
- **Protective stop:** open ≤ stop fills at the open (a gap through it); otherwise low ≤ stop
  fills at the stop.
"""

from __future__ import annotations


def limit_on_open(open_price: float, limit: float) -> float | None:
    return open_price if 0 < open_price <= limit else None


def stop_fill(open_price: float, low: float, stop: float) -> float | None:
    if open_price <= stop:
        return open_price
    if low <= stop:
        return stop
    return None
