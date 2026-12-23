"""Daily portfolio simulator for ALT-SWING-01 (alt-data PR-2026-12-23-swing-relative-strength).

Drives the pure rule core in ``app.swing`` session by session. The live runner will call the
same functions, so the only thing simulated here is the fills. Each session runs in this order:

1. Cash earns BIL's close-to-close total return (cash is held in BIL).
2. At the open:
   - exits scheduled at the previous review fill (if the stock has a bar);
   - then limit-on-open entries fill if open ≤ limit, cut to the cash available.
3. Intraday, stops fill: open ≤ stop exits at the open, else low ≤ stop exits at the stop.
4. At the close:
   - delisting exits at the last bar;
   - stops are raised to breakeven for the next session;
   - equity is marked and the peak updated.
5. On review days (the last session of each week):
   - the regime check;
   - review exits for held stocks;
   - on the first review of the month, entry orders for the next open.

Signals on day D see only rows ≤ D (``_bars`` slices up to D). ``tests/swing/test_simulator.py``
proves that altering every bar after D leaves D's decisions unchanged.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

import numpy as np
import pandas as pd

from app.swing import exits, signals, sizing
from app.swing import indicators as ind
from app.swing.exits import ExitReason
from app.swing.rules import SwingRules
from app.swing.signals import Bars
from backtest.swing.data import Panel

TAIL_BARS = 300      # every indicator needs at most 253 bars; this keeps slices small


def dec(x: float) -> Decimal:
    """Exact Decimal of a Python or numpy float (numpy 2's repr is ``np.float64(...)``)."""
    return Decimal(repr(float(x)))


@dataclass(frozen=True)
class Costs:
    stock_side: Decimal
    bil_side: Decimal


BASE_COSTS = Costs(Decimal("0.0015"), Decimal("0.0002"))
STRESS_COSTS = Costs(Decimal("0.0030"), Decimal("0.0004"))


@dataclass
class Position:
    symbol: str
    col: int
    shares: int
    fill: float
    entry_row: int
    atr: float
    stop: float
    template_prev: bool = True


@dataclass(frozen=True)
class Order:
    symbol: str
    col: int
    shares: int
    limit: float
    atr: float


@dataclass(frozen=True)
class Trade:
    symbol: str
    entry_date: date
    exit_date: date
    shares: int
    fill: float
    exit_price: float
    reason: str
    pnl_usd: float            # net of both sides' costs
    risk_usd: float           # shares × stop distance at entry
    gap_below_stop: bool      # exited at an open below the stop


@dataclass
class Result:
    rules: SwingRules
    costs: Costs
    equity: pd.Series
    invested: pd.Series       # fraction of equity in stocks at each close
    trades: list[Trade]
    buy_notional: float
    sell_notional: float
    orders_unfilled: int
    dividends_usd: float
    decisions: dict[date, dict[str, list[str]]] = field(default_factory=dict)


def review_rows(dates: pd.DatetimeIndex) -> list[int]:
    """Row index of the last session of each calendar week (Amendment 1)."""
    iso = dates.isocalendar()
    week = (iso["year"].astype(int) * 100 + iso["week"].astype(int)).to_numpy()
    return [i for i in range(len(dates)) if i == len(dates) - 1 or week[i + 1] != week[i]]


def first_reviews_of_month(dates: pd.DatetimeIndex, reviews: list[int]) -> set[int]:
    out, seen = set(), set()
    for r in reviews:
        key = (dates[r].year, dates[r].month)
        if key not in seen:
            seen.add(key)
            out.add(r)
    return out


class Simulator:
    """One run of one variant over one window."""

    def __init__(self, panel: Panel, rules: SwingRules, costs: Costs, start: str, end: str,
                 initial_equity: Decimal = Decimal(25_000)) -> None:
        self.p, self.rules, self.costs = panel, rules, costs
        dates = panel.dates
        self.start_row = int(dates.searchsorted(pd.Timestamp(start)))
        self.end_row = int(dates.searchsorted(pd.Timestamp(end), side="right")) - 1
        self.valid_count = np.cumsum(~np.isnan(panel.close), axis=0)
        reviews = review_rows(dates)
        self.reviews = set(reviews)
        self.entry_reviews = first_reviews_of_month(dates, reviews)
        self.bil = panel.benchmark_returns["BIL"].to_numpy()
        self.cash = initial_equity
        self.peak = initial_equity
        self.positions: dict[str, Position] = {}
        self.pending_exits: dict[str, ExitReason] = {}
        self.pending_orders: list[Order] = []
        self.trades: list[Trade] = []
        self.equity: list[float] = []
        self.invested: list[float] = []
        self.buy_notional = 0.0
        self.sell_notional = 0.0
        self.orders_unfilled = 0
        self.dividends_usd = 0.0
        self.decisions: dict[date, dict[str, list[str]]] = {}
        self.last_close: dict[int, float] = {}

    # ── helpers ───────────────────────────────────────────────────────────────

    def _bars(self, col: int, row: int) -> Bars | None:
        """The symbol's bars ending at ``row`` (only rows ≤ row: no look-ahead)."""
        if self.valid_count[row, col] < self.rules.min_bars or np.isnan(self.p.close[row, col]):
            return None
        lo = max(0, row - 2 * TAIL_BARS)
        sl = slice(lo, row + 1)
        mask = ~np.isnan(self.p.close[sl, col])
        take = slice(-TAIL_BARS, None)
        return Bars(
            open=self.p.open[sl, col][mask][take].tolist(),
            high=self.p.high[sl, col][mask][take].tolist(),
            low=self.p.low[sl, col][mask][take].tolist(),
            close=self.p.close[sl, col][mask][take].tolist(),
            volume=self.p.volume[sl, col][mask][take].tolist(),
            raw_close=float(self.p.raw_close[row, col]),
        )

    def _has_bar(self, row: int, col: int) -> bool:
        return not np.isnan(self.p.close[row, col])

    def _sell(self, pos: Position, price: float, row: int, reason: ExitReason) -> None:
        c = self.costs
        gross = dec(price) * pos.shares
        proceeds = gross * (1 - c.stock_side)
        self.cash += proceeds * (1 - c.bil_side)          # proceeds go back into BIL
        self.sell_notional += float(gross)
        cost_in = dec(pos.fill) * pos.shares * (1 + c.stock_side)
        self.trades.append(Trade(
            symbol=pos.symbol, entry_date=self.p.dates[pos.entry_row].date(),
            exit_date=self.p.dates[row].date(), shares=pos.shares, fill=pos.fill,
            exit_price=price, reason=reason.value, pnl_usd=float(proceeds - cost_in),
            risk_usd=pos.shares * self.rules.stop_atr * pos.atr,
            gap_below_stop=reason is ExitReason.STOP and price < pos.stop))
        del self.positions[pos.symbol]

    def _equity(self) -> Decimal:
        value = sum((dec(self.last_close[p.col]) * p.shares
                     for p in self.positions.values()), Decimal(0))
        return self.cash + value

    # ── session steps ─────────────────────────────────────────────────────────

    def _credit_dividends(self, row: int) -> None:
        """Positions held overnight into an ex-date get the dividend (into BIL)."""
        for pos in self.positions.values():
            rate = self.p.dividends.get(pos.col, {}).get(row)
            if rate:
                cash = dec(rate) * pos.shares
                self.cash += cash * (1 - self.costs.bil_side)
                self.dividends_usd += float(cash)

    def _open(self, row: int) -> None:
        for sym, reason in list(self.pending_exits.items()):
            pos = self.positions.get(sym)
            if pos is None:
                del self.pending_exits[sym]
            elif self._has_bar(row, pos.col):
                self._sell(pos, float(self.p.open[row, pos.col]), row, reason)
                del self.pending_exits[sym]
        orders, self.pending_orders = self.pending_orders, []
        for o in orders:
            self._fill_entry(o, row)

    def _fill_entry(self, o: Order, row: int) -> None:
        price = self.p.open[row, o.col]
        fill = None if np.isnan(price) else exits.entry_fill(float(price), o.limit)
        if fill is None or o.symbol in self.positions:
            self.orders_unfilled += 1
            return
        c = self.costs
        spendable = self.cash * (1 - c.bil_side)
        shares = sizing.affordable_shares(o.shares, dec(fill), spendable, c.stock_side)
        if shares < 1:
            self.orders_unfilled += 1
            return
        gross = dec(fill) * shares
        self.cash -= gross * (1 + c.stock_side) * (1 + c.bil_side)   # BIL sold to fund it
        self.buy_notional += float(gross)
        self.positions[o.symbol] = Position(
            symbol=o.symbol, col=o.col, shares=shares, fill=fill, entry_row=row, atr=o.atr,
            stop=exits.initial_stop(fill, o.atr, self.rules))
        self.last_close[o.col] = fill

    def _intraday_stops(self, row: int) -> None:
        for pos in list(self.positions.values()):
            if not self._has_bar(row, pos.col):
                continue
            px = exits.stop_fill(float(self.p.open[row, pos.col]),
                                 float(self.p.low[row, pos.col]), pos.stop)
            if px is not None:
                self.pending_exits.pop(pos.symbol, None)
                self._sell(pos, px, row, ExitReason.STOP)

    def _close(self, row: int) -> None:
        last_session = len(self.p.dates) - 1
        for pos in list(self.positions.values()):
            if not self._has_bar(row, pos.col):
                continue
            close = float(self.p.close[row, pos.col])
            self.last_close[pos.col] = close
            if self.p.last_row[pos.col] == row and row < last_session:
                self.pending_exits.pop(pos.symbol, None)
                self._sell(pos, close, row, ExitReason.DELISTED)
                continue
            pos.stop = exits.raised_stop(pos.stop, pos.fill, pos.atr, close, self.rules)
        eq = self._equity()
        self.peak = max(self.peak, eq)
        self.equity.append(float(eq))
        self.invested.append(float((eq - self.cash) / eq) if eq > 0 else 0.0)

    def _universe(self, row: int) -> tuple[dict[str, int], dict[int, Bars]]:
        adv: dict[str, float] = {}
        bars_by_col: dict[int, Bars] = {}
        for col in np.flatnonzero(self.valid_count[row] >= self.rules.min_bars):
            bars = self._bars(int(col), row)
            if bars is None:
                continue
            liq = signals.liquidity(bars, self.rules)
            if liq is not None:
                adv[self.p.symbols[col]] = liq
                bars_by_col[int(col)] = bars
        universe = signals.select_universe(adv, self.rules)
        col_of = {self.p.symbols[c]: c for c in bars_by_col}
        scores = {s: sc for s in universe
                  if (sc := signals.rank_score(bars_by_col[col_of[s]], self.rules)) is not None}
        return signals.rank(scores), {c: b for c, b in bars_by_col.items()
                                      if self.p.symbols[c] in universe}

    def _sessions_until_split(self, col: int, row: int) -> int | None:
        ahead = [r for r in self.p.split_sessions.get(col, ()) if r > row]
        return min(ahead) - row if ahead else None

    def _review(self, row: int) -> None:
        day = self.p.dates[row].date()
        log: dict[str, list[str]] = {"exits": [], "entries": []}
        self.decisions[day] = log
        reg = signals.regime(self.p.spy_close[:row + 1].tolist(), self.rules)
        if reg.force_exit:
            for sym in self.positions:
                self.pending_exits[sym] = ExitReason.REGIME
                log["exits"].append(f"{sym}:regime")
            return
        ranks, universe_bars = self._universe(row)
        for pos in self.positions.values():
            bars = universe_bars.get(pos.col) or self._bars(pos.col, row)
            if bars is None:
                continue
            now = signals.passes_trend_template(bars, self.rules)
            reason = exits.review_exit(bars, ranks.get(pos.symbol), now, pos.template_prev,
                                       self.rules)
            pos.template_prev = now
            if reason is not None:
                self.pending_exits[pos.symbol] = reason
                log["exits"].append(f"{pos.symbol}:{reason.value}")
        if row in self.entry_reviews and reg.entries_allowed:
            self._plan_entries(row, ranks, universe_bars, log)

    def _plan_entries(self, row: int, ranks: dict[str, int], universe_bars: dict[int, Bars],
                      log: dict[str, list[str]]) -> None:
        r, c = self.rules, self.costs
        held_after = len(self.positions) - len(self.pending_exits)
        slots = r.max_positions - held_after
        if slots <= 0:
            return
        col_of = {self.p.symbols[col]: col for col in universe_bars}
        available = self.cash + sum(
            (dec(self.last_close[self.positions[s].col]) * self.positions[s].shares
             * (1 - c.stock_side) for s in self.pending_exits if s in self.positions), Decimal(0))
        equity = self._equity()
        orders: list[Order] = []
        for sym in sorted((s for s, k in ranks.items() if k <= r.entry_rank), key=ranks.__getitem__):
            if len(orders) >= slots:
                break
            col = col_of[sym]
            bars = universe_bars[col]
            if sym in self.positions or not signals.passes_trend_template(bars, r):
                continue
            if signals.split_blocked(self._sessions_until_split(col, row), r):
                continue
            atr = ind.atr(bars.high, bars.low, bars.close, r.atr_window)
            if atr is None or atr <= 0:
                continue
            shares = sizing.planned_shares(equity, self.peak, atr, bars.close[-1], available, r)
            if shares < 1:
                continue
            limit = exits.entry_limit(bars.close[-1], r)
            available -= dec(limit) * shares * (1 + c.stock_side)
            orders.append(Order(symbol=sym, col=col, shares=shares, limit=limit, atr=atr))
            log["entries"].append(f"{sym}:{shares}@{limit:.2f}")
        self.pending_orders = orders

    # ── run ───────────────────────────────────────────────────────────────────

    def rows(self) -> Iterator[int]:
        return iter(range(self.start_row, self.end_row + 1))

    def run(self) -> Result:
        for row in self.rows():
            self.cash *= Decimal(1) + dec(self.bil[row])
            self._credit_dividends(row)
            self._open(row)
            self._intraday_stops(row)
            self._close(row)
            if row in self.reviews and row < self.end_row:
                self._review(row)
        index = self.p.dates[self.start_row:self.end_row + 1]
        return Result(rules=self.rules, costs=self.costs,
                      equity=pd.Series(self.equity, index=index, name=self.rules.name),
                      invested=pd.Series(self.invested, index=index),
                      trades=self.trades, buy_notional=self.buy_notional,
                      sell_notional=self.sell_notional, orders_unfilled=self.orders_unfilled,
                      dividends_usd=self.dividends_usd, decisions=self.decisions)


def simulate(panel: Panel, rules: SwingRules, costs: Costs, start: str, end: str,
             initial_equity: Decimal = Decimal(25_000)) -> Result:
    return Simulator(panel, rules, costs, start, end, initial_equity).run()
