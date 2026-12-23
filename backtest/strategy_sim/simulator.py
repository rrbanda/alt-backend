"""Daily simulator for any Strategy SDK strategy (ADR-010).

Per session, in this order:

1. Cash earns BIL's close-to-close total return (cash is parked in BIL); holdings held overnight
   into an ex-date get their dividend.
2. Open:
   - exits decided at the previous close fill (if the symbol has a bar);
   - then limit-on-open entries, cut to the cash available.
3. Intraday: stops fill (open first).
4. Close:
   - delisting exits at the last bar;
   - a rebalance decided at the previous close fills market-on-close;
   - the book is marked and the peak updated.
5. ``strategy.decide(view, book)`` runs, except on the final session, where nothing could fill.
   Its decisions are queued: stop raises from the next session, exits and entries at the next
   open, the rebalance at the next close. Entries are taken in priority order up to
   ``max_new_entries``, each cut to the cash available after the exits (valued at today's close).

The strategy sees a ``PanelView`` truncated at today, so it can't read the future.
``tests/strategy_sdk/test_simulator.py`` proves that by perturbing future bars.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

import numpy as np
import pandas as pd

from app.strategy_sdk import (
    CASH,
    Bars,
    BookView,
    Calendar,
    Decisions,
    Enter,
    Holding,
    MetaValue,
    Strategy,
)
from app.strategy_sdk.fills import limit_on_open, stop_fill
from app.strategy_sdk.sizing import affordable, dec, floor_int
from backtest.swing.data import Panel

TAIL_BARS = 300      # every SDK indicator needs ≤ 253 bars; this keeps view slices small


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
    stop: float | None
    stop_offset: float | None
    meta: dict[str, MetaValue] = field(default_factory=dict)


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
    risk_usd: float           # shares × stop offset at entry (0 without a stop)
    gap_below_stop: bool


@dataclass
class Result:
    strategy_id: str
    digest: str
    costs: Costs
    equity: pd.Series
    invested: pd.Series
    trades: list[Trade]
    buy_notional: float
    sell_notional: float
    orders_unfilled: int
    dividends_usd: float
    decisions: dict[date, dict[str, list[str]]] = field(default_factory=dict)


class PanelView:
    """``MarketView`` over a panel at one row: everything ends at that row."""

    def __init__(self, sim: Simulator, row: int) -> None:
        self._s, self._row = sim, row

    @property
    def day(self) -> date:
        day: date = self._s.sessions[self._row]
        return day

    @property
    def calendar(self) -> Calendar:
        return self._s.calendar

    def bars(self, symbol: str) -> Bars | None:
        return self._s.bars(self._s.col_of[symbol], self._row) if symbol in self._s.col_of else None

    def stock_universe(self) -> Sequence[str]:
        return self._s.universe_symbols(self._row)

    def history_length(self, symbol: str) -> int:
        col = self._s.col_of.get(symbol)
        return 0 if col is None else int(self._s.valid_count[self._row, col])

    def closes(self, symbol: str) -> Sequence[float]:
        if symbol == "SPY":
            return self._s.p.spy_close[:self._row + 1].tolist()   # type: ignore[no-any-return]
        col = self._s.col_of[symbol]
        series = self._s.p.close[:self._row + 1, col]
        return series[~np.isnan(series)].tolist()                  # type: ignore[no-any-return]

    def sessions_until_split(self, symbol: str) -> int | None:
        col = self._s.col_of.get(symbol)
        ahead = [r for r in self._s.p.split_sessions.get(col, ()) if r > self._row] if col is not None else []
        return min(ahead) - self._row if ahead else None


class Simulator:
    """One run of one strategy over one window."""

    def __init__(self, panel: Panel, strategy: Strategy, costs: Costs, start: str, end: str,
                 initial_equity: Decimal = Decimal(25_000)) -> None:
        self.p, self.strategy, self.costs = panel, strategy, costs
        self.sessions: list[date] = [d.date() for d in panel.dates]
        self.calendar = Calendar(self.sessions)
        self.start_row = int(panel.dates.searchsorted(pd.Timestamp(start)))
        self.end_row = int(panel.dates.searchsorted(pd.Timestamp(end), side="right")) - 1
        self.col_of = {s: i for i, s in enumerate(panel.symbols)}
        self.valid_count = np.cumsum(~np.isnan(panel.close), axis=0)
        self.min_history = strategy.manifest.min_history
        self.instrument_cols = {self.col_of[s] for s in panel.instruments if s in self.col_of}
        self.bil = panel.benchmark_returns["BIL"].to_numpy()
        self.cash = initial_equity
        self.peak = initial_equity
        self.positions: dict[str, Position] = {}
        self.pending_exits: dict[str, str] = {}
        self.pending_entries: list[Enter] = []
        self.pending_max_new = 0
        self.pending_rebalance: dict[str, float] | None = None
        self.last_close: dict[int, float] = {}
        self.trades: list[Trade] = []
        self.equity: list[float] = []
        self.invested: list[float] = []
        self.buy_notional = self.sell_notional = self.dividends_usd = 0.0
        self.orders_unfilled = 0
        self.decisions: dict[date, dict[str, list[str]]] = {}

    # ── data access (only rows ≤ row) ─────────────────────────────────────────

    def bars(self, col: int, row: int) -> Bars | None:
        if np.isnan(self.p.close[row, col]):
            return None
        sl = slice(max(0, row - 2 * TAIL_BARS), row + 1)
        mask = ~np.isnan(self.p.close[sl, col])
        take = slice(-TAIL_BARS, None)
        return Bars(open=self.p.open[sl, col][mask][take].tolist(),
                    high=self.p.high[sl, col][mask][take].tolist(),
                    low=self.p.low[sl, col][mask][take].tolist(),
                    close=self.p.close[sl, col][mask][take].tolist(),
                    volume=self.p.volume[sl, col][mask][take].tolist(),
                    raw_close=float(self.p.raw_close[row, col]))

    def universe_symbols(self, row: int) -> list[str]:
        cols = np.flatnonzero((self.valid_count[row] >= self.min_history)
                              & ~np.isnan(self.p.close[row]))
        return [self.p.symbols[c] for c in cols if c not in self.instrument_cols]

    def _has_bar(self, row: int, col: int) -> bool:
        return not np.isnan(self.p.close[row, col])

    # ── accounting ────────────────────────────────────────────────────────────

    def _buy(self, symbol: str, col: int, shares: int, price: float, row: int,
             stop_offset: float | None, meta: dict[str, MetaValue]) -> None:
        c = self.costs
        gross = dec(price) * shares
        self.cash -= gross * (1 + c.stock_side) * (1 + c.bil_side)   # BIL sold to fund it
        self.buy_notional += float(gross)
        pos = self.positions.get(symbol)
        if pos is None:
            stop = price - stop_offset if stop_offset is not None else None
            self.positions[symbol] = Position(symbol, col, shares, price, row, stop, stop_offset,
                                              dict(meta))
        else:   # rebalance top-up: average the fill
            total = pos.shares + shares
            pos.fill = (pos.fill * pos.shares + price * shares) / total
            pos.shares = total
        self.last_close[col] = price

    def _sell(self, pos: Position, price: float, row: int, reason: str,
              shares: int | None = None) -> None:
        c = self.costs
        qty = pos.shares if shares is None else shares
        gross = dec(price) * qty
        proceeds = gross * (1 - c.stock_side)
        self.cash += proceeds * (1 - c.bil_side)                      # proceeds back into BIL
        self.sell_notional += float(gross)
        cost_in = dec(pos.fill) * qty * (1 + c.stock_side)
        risk = qty * pos.stop_offset if pos.stop_offset else 0.0
        self.trades.append(Trade(
            symbol=pos.symbol, entry_date=self.sessions[pos.entry_row],
            exit_date=self.sessions[row], shares=qty, fill=pos.fill, exit_price=price,
            reason=reason, pnl_usd=float(proceeds - cost_in), risk_usd=risk,
            gap_below_stop=reason == "stop" and pos.stop is not None and price < pos.stop))
        if qty >= pos.shares:
            del self.positions[pos.symbol]
        else:
            pos.shares -= qty

    def _equity(self) -> Decimal:
        value = sum((dec(self.last_close[p.col]) * p.shares for p in self.positions.values()),
                    Decimal(0))
        return self.cash + value

    def book(self, row: int) -> BookView:
        holdings = {s: Holding(symbol=s, shares=p.shares, fill=p.fill,
                               entry_day=self.sessions[p.entry_row], stop=p.stop,
                               mark=self.last_close[p.col], meta=dict(p.meta),
                               exit_pending=s in self.pending_exits)
                    for s, p in self.positions.items()}
        return BookView(day=self.sessions[row], cash=self.cash, equity=self._equity(),
                        peak=self.peak, holdings=holdings)

    # ── session steps ─────────────────────────────────────────────────────────

    def _start_of_day(self, row: int) -> None:
        self.cash *= Decimal(1) + dec(self.bil[row])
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
        orders, self.pending_entries = self.pending_entries, []
        for o in orders:
            col = self.col_of[o.symbol]
            price = self.p.open[row, col]
            fill = None if np.isnan(price) else limit_on_open(float(price), o.limit)
            if fill is None or o.symbol in self.positions:
                self.orders_unfilled += 1
                continue
            spendable = self.cash * (1 - self.costs.bil_side)
            shares = affordable(o.shares, dec(fill), spendable, self.costs.stock_side)
            if shares < 1:
                self.orders_unfilled += 1
                continue
            self._buy(o.symbol, col, shares, fill, row, o.stop_offset, dict(o.meta))

    def _intraday_stops(self, row: int) -> None:
        for pos in list(self.positions.values()):
            if pos.stop is None or not self._has_bar(row, pos.col):
                continue
            px = stop_fill(float(self.p.open[row, pos.col]), float(self.p.low[row, pos.col]),
                           pos.stop)
            if px is not None:
                self.pending_exits.pop(pos.symbol, None)
                self._sell(pos, px, row, "stop")

    def _close(self, row: int) -> None:
        last_session = len(self.sessions) - 1
        for pos in list(self.positions.values()):
            if not self._has_bar(row, pos.col):
                continue
            close = float(self.p.close[row, pos.col])
            self.last_close[pos.col] = close
            if self.p.last_row[pos.col] == row and row < last_session:
                self.pending_exits.pop(pos.symbol, None)
                self._sell(pos, close, row, "delisted")
        if self.pending_rebalance is not None:
            self._rebalance(row, self.pending_rebalance)
            self.pending_rebalance = None
        eq = self._equity()
        self.peak = max(self.peak, eq)
        self.equity.append(float(eq))
        self.invested.append(float((eq - self.cash) / eq) if eq > 0 else 0.0)

    def _rebalance(self, row: int, weights: dict[str, float]) -> None:
        """Market-on-close to target weights: sells first, then buys cut to the cash."""
        equity = self._equity()
        targets: dict[str, int] = {}
        for sym, w in weights.items():
            if sym == CASH or w <= 0:
                continue
            col = self.col_of[sym]
            if not self._has_bar(row, col):
                continue
            targets[sym] = floor_int(equity * dec(w) / dec(float(self.p.close[row, col])))
        for sym, pos in list(self.positions.items()):
            want = targets.get(sym, 0)
            if pos.shares > want and self._has_bar(row, pos.col):
                self._sell(pos, float(self.p.close[row, pos.col]), row, "rebalance",
                           shares=pos.shares - want)
        for sym, want in sorted(targets.items()):
            col = self.col_of[sym]
            have = self.positions[sym].shares if sym in self.positions else 0
            price = float(self.p.close[row, col])
            spendable = self.cash * (1 - self.costs.bil_side)
            qty = affordable(want - have, dec(price), spendable, self.costs.stock_side)
            if qty >= 1:
                self._buy(sym, col, qty, price, row, None, {})

    def _apply(self, row: int, d: Decisions) -> None:
        log: dict[str, list[str]] = {"exits": [], "entries": []}
        for r in d.stop_raises:
            pos = self.positions.get(r.symbol)
            if pos is not None and pos.stop is not None:
                pos.stop = max(pos.stop, r.stop)
        for sym, upd in d.meta_updates.items():
            if sym in self.positions:
                self.positions[sym].meta.update(upd)
        for e in d.exits:
            if e.symbol in self.positions:
                self.pending_exits[e.symbol] = e.reason
                log["exits"].append(f"{e.symbol}:{e.reason}")
        if d.entries and d.max_new_entries > 0:
            self.pending_entries = self._plan(d)
            log["entries"] = [f"{o.symbol}:{o.shares}@{o.limit:.2f}" for o in self.pending_entries]
        if d.rebalance is not None:
            self.pending_rebalance = dict(d.rebalance.weights)
            log["entries"].append("rebalance:" + ",".join(
                f"{k}={v:g}" for k, v in sorted(self.pending_rebalance.items())))
        if log["exits"] or log["entries"]:
            self.decisions[self.sessions[row]] = log

    def _plan(self, d: Decisions) -> list[Enter]:
        c = self.costs
        available = self.cash + sum(
            (dec(self.last_close[self.positions[s].col]) * self.positions[s].shares
             * (1 - c.stock_side) for s in self.pending_exits if s in self.positions), Decimal(0))
        out: list[Enter] = []
        for e in d.entries:
            if len(out) >= d.max_new_entries:
                break
            if e.symbol in self.positions:
                continue
            limit = dec(e.limit)
            shares = min(e.shares, floor_int(available / limit)) if limit > 0 else 0
            if shares < 1:
                continue
            available -= limit * shares * (1 + c.stock_side)
            out.append(Enter(e.symbol, shares, e.limit, e.stop_offset, e.meta))
        return out

    # ── run ───────────────────────────────────────────────────────────────────

    def run(self) -> Result:
        for row in range(self.start_row, self.end_row + 1):
            self._start_of_day(row)
            self._open(row)
            self._intraday_stops(row)
            self._close(row)
            if row < self.end_row:
                self._apply(row, self.strategy.decide(PanelView(self, row), self.book(row)))
        index = self.p.dates[self.start_row:self.end_row + 1]
        m = self.strategy.manifest
        return Result(strategy_id=m.strategy_id, digest=m.digest(), costs=self.costs,
                      equity=pd.Series(self.equity, index=index, name=m.strategy_id),
                      invested=pd.Series(self.invested, index=index), trades=self.trades,
                      buy_notional=self.buy_notional, sell_notional=self.sell_notional,
                      orders_unfilled=self.orders_unfilled, dividends_usd=self.dividends_usd,
                      decisions=self.decisions)


def simulate(panel: Panel, strategy: Strategy, costs: Costs, start: str, end: str,
             initial_equity: Decimal = Decimal(25_000)) -> Result:
    return Simulator(panel, strategy, costs, start, end, initial_equity).run()
