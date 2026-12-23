"""D2 balanced trend on the Strategy SDK: the SDK's reference for target-weight rebalancing.

Rule (alt-data PR-2026-12-21-goal-portfolios, adopted 2026-12-21; live: ``app/allocator``):
- 60% S&P 500 and 40% 7-10y Treasuries;
- each sleeve is held only while its signal ETF closes above its 200-day SMA, otherwise it sits
  in cash (BIL);
- decided on the month's second-to-last session close, traded at the last close.

The backtest held SPY. The live allocator holds IVV for the S&P sleeve (ALT-ORB-01 trades SPY in
the same account), so the held symbol is a parameter.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.strategy_sdk import (
    CASH,
    NO_DECISIONS,
    BookView,
    Decisions,
    MarketView,
    Rebalance,
    StrategyManifest,
    screens,
)

VERSION = "D2.1.0.0"


@dataclass(frozen=True)
class D2Params:
    sma_days: int = 200
    # (signal symbol, held symbol, weight)
    sleeves: tuple[tuple[str, str, float], ...] = (("SPY", "SPY", 0.6), ("IEF", "IEF", 0.4))
    min_history: int = 253          # the trial's first rebalance needs 253 sessions of data


class D2BalancedTrend:
    def __init__(self, params: D2Params = D2Params()) -> None:   # noqa: B008 — frozen dataclass
        self.p = params
        signals = {s for s, _, _ in params.sleeves}
        symbols = tuple(sorted(signals | {h for _, h, _ in params.sleeves}))
        self.manifest = StrategyManifest(
            strategy_id="d2-balanced-trend", version=VERSION,
            params={"sma_days": params.sma_days, "sleeves": params.sleeves,
                    "min_history": params.min_history},
            instruments=symbols, uses_stock_universe=False, min_history=params.min_history)

    def decide(self, view: MarketView, book: BookView) -> Decisions:
        nxt = view.calendar.next_session(view.day)
        if nxt is None or not view.calendar.is_last_of_month(nxt):
            return NO_DECISIONS                       # decide only on the second-to-last session
        weights: dict[str, float] = {}
        for signal, held, w in self.p.sleeves:
            closes = view.closes(signal)
            if len(closes) < self.p.min_history:
                return NO_DECISIONS                   # never guess a trend
            key = held if screens.above_sma(closes, self.p.sma_days) else CASH
            weights[key] = weights.get(key, 0.0) + w
        return Decisions(rebalance=Rebalance(weights))
