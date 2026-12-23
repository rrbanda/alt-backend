"""ALT-SWING-01 on the Strategy SDK: regime-gated relative-strength swing.

Rules: alt-data PR-2026-12-23-swing-relative-strength (+ Amendment 1). Its trial failed
(T-2026-12-23-swing-relative-strength, F-0009), so this strategy is never traded. It is the
SDK's reference implementation for per-stock entries, stops and exits, and must reproduce that
trial exactly.

decide() runs after every close:
- **Every session:** raise a holding's stop to its fill once the close reaches fill + 3 × ATR.
- **Last session of each week:** apply the regime exit, or the review exits (trail SMA / rank /
  template failed two reviews in a row).
- **First week-end of each month:** while SPY > SMA200, also propose entries from the top-30
  ranks, in rank order.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from app.strategy_sdk import (
    NO_DECISIONS,
    Bars,
    BookView,
    Decisions,
    Enter,
    Exit,
    MarketView,
    MetaValue,
    RaiseStop,
    StrategyManifest,
    screens,
    sizing,
)
from app.strategy_sdk import indicators as ind

VERSION = "ALT-SWING-01.0.2.0"


@dataclass(frozen=True)
class SwingParams:
    name: str = "S1"
    min_price: float = 10.0
    min_adv_usd: float = 25_000_000.0
    adv_window: int = 50
    universe_size: int = 500
    excluded_symbols: frozenset[str] = field(
        default_factory=lambda: frozenset({"IVV", "IEF", "BIL"}))
    sma_fast: int = 50
    sma_mid: int = 150
    sma_slow: int = 200
    slow_rising_lag: int = 20
    high_window: int = 252
    near_high_frac: float = 0.75
    rank_window: int = 90
    max_daily_move: float = 0.15
    entry_rank: int = 30
    exit_rank: int = 100
    regime_sma: int = 200
    regime_exit_frac: float = 0.97
    trail_sma: int = 50
    entry_limit_frac: float = 1.02
    atr_window: int = 20
    stop_atr: float = 2.0
    breakeven_atr: float = 3.0
    risk_frac: Decimal = Decimal("0.0075")
    throttle_risk_frac: Decimal = Decimal("0.00375")
    throttle_drawdown: Decimal = Decimal("0.08")
    max_position_frac: Decimal = Decimal("0.12")
    max_positions: int = 12
    split_block_sessions: int = 2

    @property
    def min_bars(self) -> int:
        return max(self.high_window + 1, self.sma_slow + self.slow_rising_lag,
                   self.rank_window + 1, self.adv_window, self.atr_window + 1, self.trail_sma)


S1 = SwingParams(name="S1", trail_sma=50)
S2 = SwingParams(name="S2", trail_sma=100)


class AltSwing01:
    """``Strategy`` implementation; one instance per variant."""

    def __init__(self, params: SwingParams = S1) -> None:
        self.p = params
        self.manifest = StrategyManifest(
            strategy_id=f"alt-swing-01-{params.name.lower()}", version=VERSION,
            params={k: getattr(params, k) for k in params.__dataclass_fields__},
            instruments=("SPY",), uses_stock_universe=True, min_history=params.min_bars)

    # ── helpers ───────────────────────────────────────────────────────────────

    def _template(self, bars: Bars) -> bool:
        p = self.p
        return screens.trend_template(bars, fast=p.sma_fast, mid=p.sma_mid, slow=p.sma_slow,
                                      slow_rising_lag=p.slow_rising_lag,
                                      high_window=p.high_window, near_high_frac=p.near_high_frac)

    def _universe(self, view: MarketView) -> tuple[dict[str, int], dict[str, Bars]]:
        p = self.p
        adv: dict[str, float] = {}
        bars_by_sym: dict[str, Bars] = {}
        for sym in view.stock_universe():
            bars = view.bars(sym)
            if bars is None:
                continue
            liq = screens.avg_dollar_volume_if_liquid(
                bars, min_bars=p.min_bars, min_price=p.min_price, window=p.adv_window,
                min_adv_usd=p.min_adv_usd)
            if liq is not None:
                adv[sym] = liq
                bars_by_sym[sym] = bars
        universe = screens.top_by_value(adv, p.universe_size, p.excluded_symbols)
        scores = {s: sc for s in universe
                  if (sc := screens.momentum_score(bars_by_sym[s], window=p.rank_window,
                                                   max_daily_move=p.max_daily_move)) is not None}
        return screens.rank(scores), {s: b for s, b in bars_by_sym.items() if s in universe}

    def _stop_raises(self, view: MarketView, book: BookView) -> list[RaiseStop]:
        out = []
        for h in book.holdings.values():
            atr = float(h.meta.get("atr", 0.0))
            if h.stop is None or atr <= 0 or view.bars(h.symbol) is None:
                continue
            if h.mark >= h.fill + self.p.breakeven_atr * atr and h.stop < h.fill:
                out.append(RaiseStop(h.symbol, h.fill))
        return out

    def _review_exit(self, bars: Bars, rank: int | None, now: bool, prev: bool) -> str | None:
        trail = ind.sma(bars.close, self.p.trail_sma)
        if trail is not None and bars.close[-1] < trail:
            return "trail_sma"
        if rank is None or rank > self.p.exit_rank:
            return "rank"
        if not now and not prev:
            return "template"
        return None

    # ── Strategy ──────────────────────────────────────────────────────────────

    def decide(self, view: MarketView, book: BookView) -> Decisions:
        raises = self._stop_raises(view, book)
        if not view.calendar.is_last_of_week(view.day):
            return Decisions(stop_raises=raises) if raises else NO_DECISIONS
        reg = screens.sma_regime(view.closes("SPY"), sma=self.p.regime_sma,
                                 exit_frac=self.p.regime_exit_frac)
        if reg.force_exit:
            return Decisions(stop_raises=raises,
                             exits=[Exit(s, "regime") for s in book.holdings])
        ranks, universe_bars = self._universe(view)
        exits: list[Exit] = []
        meta: dict[str, dict[str, MetaValue]] = {}
        for h in book.holdings.values():
            bars = universe_bars.get(h.symbol) or view.bars(h.symbol)
            if bars is None:
                continue
            now = self._template(bars)
            reason = self._review_exit(bars, ranks.get(h.symbol), now,
                                       bool(h.meta.get("template_prev", True)))
            meta[h.symbol] = {"template_prev": now}
            if reason is not None:
                exits.append(Exit(h.symbol, reason))
        entries: list[Enter] = []
        slots = 0
        if view.calendar.is_first_week_end_of_month(view.day) and reg.entries_allowed:
            leaving = {e.symbol for e in exits} | {s for s, h in book.holdings.items()
                                                    if h.exit_pending}
            slots = self.p.max_positions - (len(book.holdings) - len(leaving))
            if slots > 0:
                entries = self._entries(view, book, ranks, universe_bars)
        return Decisions(exits=exits, entries=entries, max_new_entries=max(slots, 0),
                         stop_raises=raises, meta_updates=meta)

    def _entries(self, view: MarketView, book: BookView, ranks: dict[str, int],
                 universe_bars: dict[str, Bars]) -> list[Enter]:
        p = self.p
        risk = sizing.throttled_risk(book.equity, book.peak, risk=p.risk_frac,
                                     throttled=p.throttle_risk_frac, drawdown=p.throttle_drawdown)
        out = []
        eligible = [s for s, k in ranks.items() if k <= p.entry_rank]
        for sym in sorted(eligible, key=ranks.__getitem__):
            bars = universe_bars[sym]
            if sym in book.holdings or not self._template(bars):
                continue
            if screens.split_blocked(view.sessions_until_split(sym), p.split_block_sessions):
                continue
            atr = ind.atr(bars.high, bars.low, bars.close, p.atr_window)
            if atr is None or atr <= 0:
                continue
            limit = bars.close[-1] * p.entry_limit_frac
            shares = sizing.risk_shares(book.equity, risk, p.stop_atr * atr,
                                        max_position_frac=p.max_position_frac, ref_price=limit)
            if shares < 1:
                continue
            out.append(Enter(sym, shares, limit, stop_offset=p.stop_atr * atr,
                             meta={"atr": atr, "template_prev": True}))
        return out
