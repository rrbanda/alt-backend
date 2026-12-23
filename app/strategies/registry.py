"""Registered strategies: the explicit list the trial runner and the strategy host may load.

Edited by human merge only. An agent's strategy PR adds a package under ``app/strategies/<id>/``
but never this file (``scripts/strategy_pr_gate.py``), so nothing generated can run in shadow or
paper until a person registers it here.
"""

from __future__ import annotations

from collections.abc import Callable

from app.strategies.alt_swing_01 import S1, S2, AltSwing01
from app.strategies.d2_balanced_trend import D2BalancedTrend
from app.strategy_sdk import Strategy

# strategy id → (package directory name, factory)
REGISTRY: dict[str, tuple[str, Callable[[], Strategy]]] = {
    "alt-swing-01-s1": ("alt_swing_01", lambda: AltSwing01(S1)),
    "alt-swing-01-s2": ("alt_swing_01", lambda: AltSwing01(S2)),
    "d2-balanced-trend": ("d2_balanced_trend", D2BalancedTrend),
}


def factory(strategy_id: str) -> Callable[[], Strategy]:
    try:
        return REGISTRY[strategy_id][1]
    except KeyError:
        raise KeyError(f"{strategy_id!r} is not registered (app/strategies/registry.py)") from None
