"""Per-session market-regime flags, computed point-in-time the way live computes them.

Shared by the engine (to apply a regime playbook on the sessions its condition holds) and
the experiment runner (to measure a playbook experiment on those same sessions only), so
both arms of a claim always see the identical regime day list.

Conditions (the live worker's own pre-session regime inputs, app/orb_session.py
``_check_spy_regime``; backtest/live_entry.py reproduces them from cached daily bars):

* ``spy_below_sma200`` — SPY's last close before the session is below its 200-day mean.
  Undefined (False) until 200 daily bars precede the session.
* ``vix_stress`` — VIXY moved more than 5 % between its last two daily closes.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import date

CONDITIONS: tuple[str, ...] = ("spy_below_sma200", "vix_stress")
CONDITION_DESCRIPTIONS: dict[str, str] = {
    "spy_below_sma200": "SPY's prior close is below its 200-day simple moving average "
                        "(live: _check_spy_regime; bear regime)",
    "vix_stress": "VIXY moved more than 5% between its last two daily closes before the "
                  "session (live: _check_spy_regime; volatility stress)",
}

DailyLoader = Callable[[str, date, date], Sequence[tuple[date, float]]]


def regime_flags(start: date, end: date, days: Sequence[date],
                 loader: DailyLoader | None = None) -> dict[date, dict[str, bool]]:
    """{session: {condition: bool}} for every session in ``days`` (no look-ahead)."""
    from backtest.live_entry import spy_regime, vix_stress  # noqa: PLC0415

    if loader is None:
        from backtest.engine import _daily_closes  # noqa: PLC0415
        loader = _daily_closes
    spy = list(loader("SPY", start, end))
    vixy = list(loader("VIXY", start, end))
    return {d: {"spy_below_sma200": spy_regime(spy, d)[1], "vix_stress": vix_stress(vixy, d)}
            for d in days}
