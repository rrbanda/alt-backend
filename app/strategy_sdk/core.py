"""Strategy SDK core: the contract between a strategy (decides) and the framework (acts).

ADR-010. A strategy is a class with a ``manifest`` and one pure method::

    def decide(self, view: MarketView, book: BookView) -> Decisions

The framework (the backtest simulator now; the shadow/paper host later) calls ``decide``
after every session's close. It turns the returned ``Decisions`` into orders:
- exits and entries at the next open;
- stop raises from the next session;
- a target-weight rebalance at the next close (market-on-close).

It owns fills, costs, cash (parked in BIL), dividends, delistings and the ledger. A strategy
never sees the future: ``MarketView`` is truncated at the session it describes.

Pure: no I/O, clock or randomness anywhere in this package.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Protocol, runtime_checkable

MetaValue = float | int | bool | str


@dataclass(frozen=True)
class Bars:
    """One symbol's daily bars, oldest→newest, ending at the view's day (split-adjusted).

    ``raw_close`` is that day's unadjusted close: absolute price filters must not see future
    splits.
    """

    open: Sequence[float]
    high: Sequence[float]
    low: Sequence[float]
    close: Sequence[float]
    volume: Sequence[float]
    raw_close: float

    def __len__(self) -> int:
        return len(self.close)


@dataclass(frozen=True)
class Calendar:
    """Trading sessions, known in advance (a calendar is not market data, so no look-ahead)."""

    sessions: Sequence[date]

    def _index(self, day: date) -> int:
        lo, hi = 0, len(self.sessions)
        while lo < hi:
            mid = (lo + hi) // 2
            if self.sessions[mid] < day:
                lo = mid + 1
            else:
                hi = mid
        if lo == len(self.sessions) or self.sessions[lo] != day:
            raise ValueError(f"{day} is not a session")
        return lo

    def next_session(self, day: date) -> date | None:
        i = self._index(day) + 1
        return self.sessions[i] if i < len(self.sessions) else None

    def is_last_of_week(self, day: date) -> bool:
        nxt = self.next_session(day)
        return nxt is None or nxt.isocalendar()[:2] != day.isocalendar()[:2]

    def is_last_of_month(self, day: date) -> bool:
        nxt = self.next_session(day)
        return nxt is None or (nxt.year, nxt.month) != (day.year, day.month)

    def is_first_week_end_of_month(self, day: date) -> bool:
        """``day`` is a week's last session, and no earlier week-end falls in its month."""
        if not self.is_last_of_week(day):
            return False
        i = self._index(day) - 1
        while i >= 0 and (self.sessions[i].year, self.sessions[i].month) == (day.year, day.month):
            if self.is_last_of_week(self.sessions[i]):
                return False
            i -= 1
        return True


class MarketView(Protocol):
    """What a strategy may know at the close of ``day``. Every series ends at ``day``."""

    @property
    def day(self) -> date: ...

    @property
    def calendar(self) -> Calendar: ...

    def bars(self, symbol: str) -> Bars | None:
        """The symbol's recent bars (enough for any SDK indicator), or None without a bar today."""
        ...

    def stock_universe(self) -> Sequence[str]:
        """Common stocks with a bar today and enough history (before any strategy filter)."""
        ...

    def history_length(self, symbol: str) -> int:
        """How many bars the symbol has up to today."""
        ...

    def closes(self, symbol: str) -> Sequence[float]:
        """Full close history of an instrument named in the manifest (e.g. SPY), up to today."""
        ...

    def sessions_until_split(self, symbol: str) -> int | None:
        """Sessions until the next scheduled split, if any (splits are announced in advance)."""
        ...


@dataclass(frozen=True)
class Holding:
    symbol: str
    shares: int
    fill: float
    entry_day: date
    stop: float | None
    mark: float                                   # last close
    meta: Mapping[str, MetaValue] = field(default_factory=dict)
    exit_pending: bool = False                    # an exit order is waiting (e.g. halted symbol)


@dataclass(frozen=True)
class BookView:
    day: date
    cash: Decimal
    equity: Decimal
    peak: Decimal
    holdings: Mapping[str, Holding]


# ── decisions ─────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Enter:
    """Buy ``shares`` limit-on-open at ``limit`` next session; stop = fill − ``stop_offset``."""

    symbol: str
    shares: int
    limit: float
    stop_offset: float | None = None
    meta: Mapping[str, MetaValue] = field(default_factory=dict)


@dataclass(frozen=True)
class Exit:
    """Sell the whole holding at the next open."""

    symbol: str
    reason: str


@dataclass(frozen=True)
class RaiseStop:
    """Set the holding's stop to ``stop`` from the next session (never lowered by the framework)."""

    symbol: str
    stop: float


@dataclass(frozen=True)
class Rebalance:
    """Hold these weights of equity from the next close (market-on-close). ``CASH`` = cash."""

    weights: Mapping[str, float]


CASH = "CASH"


@dataclass(frozen=True)
class Decisions:
    """What to do next. ``entries`` are in priority order; the framework takes up to
    ``max_new_entries``, skipping any the cash can't cover."""

    exits: Sequence[Exit] = ()
    entries: Sequence[Enter] = ()
    max_new_entries: int = 0
    stop_raises: Sequence[RaiseStop] = ()
    rebalance: Rebalance | None = None
    meta_updates: Mapping[str, Mapping[str, MetaValue]] = field(default_factory=dict)
    notes: Sequence[str] = ()


NO_DECISIONS = Decisions()


@dataclass(frozen=True)
class StrategyManifest:
    """Identity and parameters. ``params`` is everything that changes behaviour."""

    strategy_id: str
    version: str
    params: Mapping[str, object]
    instruments: tuple[str, ...] = ()      # non-universe symbols the strategy reads (e.g. SPY)
    uses_stock_universe: bool = False
    min_history: int = 0                    # bars a stock needs before it is offered

    def digest(self) -> str:
        """Stable 12-hex digest of the identity and every parameter."""
        def norm(v: object) -> object:
            if isinstance(v, frozenset | set):
                return sorted(map(str, v))
            if isinstance(v, Mapping):
                return {str(k): norm(x) for k, x in v.items()}
            return str(v)
        blob = json.dumps({"id": self.strategy_id, "version": self.version,
                           "params": norm(self.params), "instruments": list(self.instruments),
                           "universe": self.uses_stock_universe, "min_history": self.min_history},
                          sort_keys=True)
        return hashlib.sha256(blob.encode()).hexdigest()[:12]


@runtime_checkable
class Strategy(Protocol):
    manifest: StrategyManifest

    def decide(self, view: MarketView, book: BookView) -> Decisions: ...
