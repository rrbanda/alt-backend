"""ALT-SWING-01 rule manifest: the single source of truth for the backtest and the live runner.

Every number here is fixed by the alt-data pre-registration
``PR-2026-12-23-swing-relative-strength`` (and its Amendment 1). Changing one changes the
``digest()``, which every recorded decision carries, so backtest and live results can never be
compared across different rules by accident.

Pure: no I/O.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from decimal import Decimal

VERSION = "ALT-SWING-01.0.1.0"


@dataclass(frozen=True)
class SwingRules:
    """Parameters of one ALT-SWING-01 variant. Defaults are variant S1."""

    name: str = "S1"
    # Universe (day D)
    min_price: float = 10.0               # unadjusted close
    min_adv_usd: float = 25_000_000.0     # 50-day average dollar volume
    adv_window: int = 50
    universe_size: int = 500
    excluded_symbols: frozenset[str] = field(
        default_factory=lambda: frozenset({"IVV", "IEF", "BIL"}))
    # Trend template
    sma_fast: int = 50
    sma_mid: int = 150
    sma_slow: int = 200
    slow_rising_lag: int = 20
    high_window: int = 252
    near_high_frac: float = 0.75
    # Rank (Clenow)
    rank_window: int = 90
    max_daily_move: float = 0.15
    entry_rank: int = 30
    exit_rank: int = 100
    # Regime (SPY)
    regime_sma: int = 200
    regime_exit_frac: float = 0.97
    # Exits
    trail_sma: int = 50                   # S1: 50, S2: 100
    template_fail_reviews: int = 2
    # Orders and stops
    entry_limit_frac: float = 1.02
    atr_window: int = 20
    stop_atr: float = 2.0
    breakeven_atr: float = 3.0
    # Sizing
    risk_frac: Decimal = Decimal("0.0075")
    throttle_risk_frac: Decimal = Decimal("0.00375")
    throttle_drawdown: Decimal = Decimal("0.08")
    max_position_frac: Decimal = Decimal("0.12")
    max_positions: int = 12
    # Corporate events
    split_block_sessions: int = 2

    @property
    def min_bars(self) -> int:
        """Bars a symbol needs before it is eligible (Amendment 1: 253)."""
        return max(
            self.high_window + 1,
            self.sma_slow + self.slow_rising_lag,
            self.rank_window + 1,
            self.adv_window,
            self.atr_window + 1,
            self.trail_sma,
        )

    def digest(self) -> str:
        """Stable 12-hex digest of every parameter (sets sorted, Decimals as strings)."""
        payload = {k: sorted(v) if isinstance(v, frozenset) else str(v)
                   for k, v in asdict(self).items()}
        blob = json.dumps({"version": VERSION, **payload}, sort_keys=True)
        return hashlib.sha256(blob.encode()).hexdigest()[:12]


S1 = SwingRules(name="S1", trail_sma=50)
S2 = SwingRules(name="S2", trail_sma=100)
VARIANTS: tuple[SwingRules, ...] = (S1, S2)
