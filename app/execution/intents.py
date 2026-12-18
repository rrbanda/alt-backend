"""Order intents — pure data, no broker dependency.

The strategy produces intents; the executor processes them.
Intents are broker-agnostic: they describe WHAT to do, not HOW.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from app.research.alt_orb import BASE_RULES, SessionRules

if TYPE_CHECKING:
    pass


class ORBPositionState(StrEnum):
    """Typed state machine for ORB positions.

    Transition graph:
      RESERVED → SUBMITTED → PROTECTED → EXITING → CLOSED
                           ↘ RECOVERING → PROTECTED (retry)
                           ↘ EXITING (EOD/emergency)
      Any state → CANCELED | REJECTED (terminal, broker-side)
    """

    RESERVED = "RESERVED"  # allocation held, entry not yet submitted
    SUBMITTED = "SUBMITTED"  # entry order live at broker, awaiting fill
    PROTECTED = "PROTECTED"  # entry filled, stop-loss active
    RECOVERING = "RECOVERING"  # entry fill confirmed but stop submission failed
    EXITING = "EXITING"  # exit order submitted (EOD or stop hit)
    CLOSED = "CLOSED"  # position fully closed, P&L recorded
    CANCELED = "CANCELED"  # entry never filled, order canceled
    REJECTED = "REJECTED"  # entry rejected by broker


# Terminal states — position can never re-enter active monitoring from these
TERMINAL_STATES: frozenset[ORBPositionState] = frozenset(
    {
        ORBPositionState.CLOSED,
        ORBPositionState.CANCELED,
        ORBPositionState.REJECTED,
    }
)


@dataclass
class ORBPosition:
    """In-memory mirror of an orb_positions DB row.

    Mutable — state transitions update this object in place and are
    reflected to the DB separately. Using a typed dataclass instead of
    dict[str, Any] means every state access is type-checked; typos in
    state names become AttributeError at load time, not runtime data bugs.
    """

    position_id: str
    symbol: str
    state: ORBPositionState
    broker_order_id: str = ""
    stop_order_id: str = ""
    actual_quantity: int = 0
    actual_avg_entry: Decimal = Decimal("0")
    actual_stop_price: Decimal | None = None
    session_id: str = ""
    is_etf_floor: bool = False
    eod_exit_attempted: bool = False
    recovering_since: datetime | None = None  # set when RECOVERING, cleared on PROTECTED

    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    def transition(self, new_state: ORBPositionState) -> None:
        """Update state; clear RECOVERING timer when leaving that state."""
        if self.state == ORBPositionState.RECOVERING and new_state != ORBPositionState.RECOVERING:
            self.recovering_since = None
        self.state = new_state


@dataclass
class ORBSessionState:
    """All mutable per-session state for the ORB worker.

    Replaces 18 module-level globals in orb_worker.py with an explicit,
    typed container. Passing this object to functions makes dependencies
    visible, enables unit testing without global teardown, and prevents
    state leaks between sessions (each session gets a fresh instance).

    Lifecycle: created at run_session() start, discarded at session end.
    """

    # Core session identity
    session_id: str
    session_date: date
    resolved_feed: str = "iex"

    # Position tracking — keyed by position_id
    active_positions: dict[str, ORBPosition] = field(default_factory=dict)
    session_entries: set[str] = field(default_factory=set)  # symbols with accepted entries

    # OR data and candidates
    or_data: dict[str, dict[str, Any]] = field(default_factory=dict)
    candidates: list[dict[str, Any]] = field(default_factory=list)

    # Entry window control
    new_entries_open: bool = True

    # Intelligence gate
    intel_tier: dict[str, str] = field(default_factory=dict)  # symbol → "approved"|"doubtful"
    intel_consumer: Any | None = None  # IntelligenceConsumer | None
    intel_fetch_time: datetime | None = None
    cand_snap_id: str | None = None
    cand_digest: str | None = None
    intel_refresh_task: asyncio.Task | None = None  # type: ignore[type-arg]
    attribution_tasks: set[asyncio.Task[None]] = field(default_factory=set)

    # P&L and risk tracking
    realized_pnl: Decimal = Decimal("0")
    spy_prior_close: Decimal | None = None
    spy_below_sma200: bool = False
    vix_stress: bool = False  # VIX > 30 at session start
    # alt-agi MarketRegimeAssessment, split into signal families so each underlying
    # signal is applied once (see orb_entry.compute_entry_size):
    #   agi_direction_multiplier — trend family (BEARISH=0.5, NEUTRAL=0.75), min'd with
    #                              local spy_below_sma200
    #   agi_tail_multiplier      — vol-stress family (elevated_tail_risk=0.5), min'd with
    #                              local vix_stress
    # regime_multiplier = product of the two, kept for logs/dashboard only.
    regime_multiplier: float = 1.0
    agi_direction_multiplier: float = 1.0
    agi_tail_multiplier: float = 1.0
    regime_fetched_at: datetime | None = None
    ranking_details: dict[str, dict[str, Any]] = field(default_factory=dict)
    intel_model_tier: str = "deterministic"  # "deterministic" or "agent"

    # Re-arm tracking
    session_rearm_count: dict[str, int] = field(default_factory=dict)

    # Confirmation tasks
    pending_confirmations: dict[str, asyncio.Task] = field(default_factory=dict)  # type: ignore[type-arg]

    # Sector rotation filter state — fetched once at OR finalization
    # Maps sector ETF symbol → True if ETF is above its N-day SMA (trading allowed)
    sector_sma_state: dict[str, bool] = field(default_factory=dict)

    # Aggregated counters for metrics/dashboard
    session_stats: dict[str, Any] = field(default_factory=dict)

    # Symbols where a buy-to-cover was already sent for an accidental short — one attempt only,
    # a second position-close could flip the account long.
    short_cover_attempted: set[str] = field(default_factory=set)

    # Fill deduplication — WebSocket reconnects can replay fill events
    processed_fill_ids: set[str] = field(default_factory=set)

    # Risk controls
    halted_symbols: set[str] = field(default_factory=set)  # trading halt / LULD pause active
    suspected_halts: dict[str, datetime] = field(default_factory=dict)  # from broker rejections
    halt_started_at: dict[str, datetime] = field(default_factory=dict)  # status-feed halts
    entries_halt_reason: str | None = None  # set once entries are blocked for the session
    unrealized_pnl: Decimal = Decimal("0")  # broker-reported, ORB symbols only
    last_flatten_at: datetime | None = None
    last_recon_at: datetime | None = None  # liveness: last periodic reconcile cycle
    stop_forbidden_count: dict[str, int] = field(default_factory=dict)  # position_id → 403s
    background_tasks: set[asyncio.Task[None]] = field(default_factory=set)

    # Full-universe RVOL selection (ALTOGUARDA_ORB_FULL_UNIVERSE_RVOL): premarket prep task
    # resolving to a FullUniverse (eligible symbols + 14-session IEX OR baselines) or None.
    full_universe_task: asyncio.Task | None = None  # type: ignore[type-arg]
    universe_source: str = "premarket"  # "premarket" | "full_universe_rvol"
    # symbol → sector from the premarket scan, for the full-universe sector cap
    full_universe_sectors: dict[str, str] = field(default_factory=dict)
    # alt-agi EligibilityAssessment hard exclusions (ALTOGUARDA_ORB_ELIGIBILITY_EXCLUSIONS):
    # symbol → alt-agi reason codes. Removed from the universe at freeze; entries refused.
    eligibility_excluded: dict[str, list[str]] = field(default_factory=dict)
    # alt-agi catalyst_veto lever: symbol → alt-agi reason codes (SEC filings since the
    # previous close, e.g. OFFERING_PRICED). Sticky for the session; entries refused.
    # Restored on F9 from session_stats["catalyst_veto"].
    catalyst_vetoed: dict[str, list[str]] = field(default_factory=dict)
    # alt-agi levers bypassed for this session (orb_utilities.disabled_agi_levers(),
    # read once at session start from ALT_AGI_LEVERS_ENABLED / ALT_AGI_LEVERS_DISABLED /
    # ALT_AGI_DOUBTFUL_SIZING_ENABLED). Not restored from DB: re-read from config on F9.
    agi_levers_disabled: frozenset[str] = field(default_factory=frozenset)
    # Symbols removed from the universe LIST by an exclusion (09:25 freeze / 09:30 re-check).
    # Never re-added, even when a newer record lifts the exclusion (no baseline/stream slot,
    # and the 09:35:30 full-universe ranking also skips them).
    eligibility_dropped: set[str] = field(default_factory=set)
    # Positions whose partially filled entry remainder was cancelled so the filled shares
    # get a live stop (OTO legs stay inactive until the entry fills completely).
    partial_entry_cancels: set[str] = field(default_factory=set)
    # Positions whose emergency close was exhausted this session (bounded retries).
    emergency_exhausted: set[str] = field(default_factory=set)
    # Background loop that keeps liquidating after a mid-session flatten until flat.
    flatten_task: asyncio.Task | None = None  # type: ignore[type-arg]
    # Non-sticky entry block while risk inputs are stale/failing (fail closed).
    risk_degraded_reason: str = ""  # derived from risk_degraded (joined); "" = healthy
    risk_degraded: set[str] = field(default_factory=set)
    unrealized_fresh_at: datetime | None = None
    risk_tick_failures: int = 0
    reserved_retry_tasks: set[asyncio.Task[None]] = field(default_factory=set)
    # Exchange-calendar close (early-close aware); caps entry TTLs at the entry cutoff.
    session_close: datetime | None = None
    # Entry cutoff / EOD start / breakeven in force (RULE_MANIFEST or a regime playbook).
    rules: SessionRules = BASE_RULES

    def reset(self) -> None:
        """Clear all mutable state for a new session. Call at session start."""
        self.active_positions.clear()
        self.session_entries.clear()
        self.or_data.clear()
        self.candidates.clear()
        self.intel_tier.clear()
        self.pending_confirmations.clear()
        self.session_rearm_count.clear()
        self.session_stats.clear()
        self.sector_sma_state.clear()
        self.new_entries_open = True
        self.realized_pnl = Decimal("0")
        self.spy_prior_close = None
        self.spy_below_sma200 = False
        self.vix_stress = False
        self.regime_multiplier = 1.0
        self.agi_direction_multiplier = 1.0
        self.agi_tail_multiplier = 1.0
        self.regime_fetched_at = None
        self.ranking_details.clear()
        self.intel_model_tier = "deterministic"
        self.intel_consumer = None
        self.intel_fetch_time = None
        self.cand_snap_id = None
        self.cand_digest = None
        self.intel_refresh_task = None
        if self.full_universe_task is not None and not self.full_universe_task.done():
            self.full_universe_task.cancel()
        self.full_universe_task = None
        self.universe_source = "premarket"
        self.full_universe_sectors.clear()
        self.eligibility_excluded.clear()
        self.catalyst_vetoed.clear()
        self.eligibility_dropped.clear()
        self.partial_entry_cancels.clear()
        self.emergency_exhausted.clear()
        if self.flatten_task is not None and not self.flatten_task.done():
            self.flatten_task.cancel()
        self.flatten_task = None
        self.risk_degraded_reason = ""
        self.risk_degraded = set()
        self.unrealized_fresh_at = None
        self.risk_tick_failures = 0
        for _t in self.reserved_retry_tasks:
            _t.cancel()
        self.reserved_retry_tasks = set()
        self.attribution_tasks.clear()
        self.processed_fill_ids.clear()
        self.short_cover_attempted.clear()
        self.halted_symbols.clear()
        self.suspected_halts.clear()
        self.halt_started_at.clear()
        self.entries_halt_reason = None
        self.unrealized_pnl = Decimal("0")
        self.last_flatten_at = None
        self.last_recon_at = None
        self.stop_forbidden_count.clear()
        self.background_tasks.clear()
        self.session_close = None


@dataclass(frozen=True)
class BuyIntent:
    """Entry order intent from strategy."""

    symbol: str
    quantity: int
    limit_price: Decimal  # used for limit orders; ignored for market orders
    client_order_id: str  # deterministic SHA256 ID, persisted before submit
    order_type: str = "limit"  # "limit" or "market"
    # Protective stop attached to the entry as an OTO stop_loss leg. There is no
    # take-profit field: ALT-ORB-01 exits only via stop or EOD flatten
    # (RULE_MANIFEST["exit_rule"]).
    stop_price: Decimal | None = None


@dataclass(frozen=True)
class StopIntent:
    """Protective stop order intent."""

    symbol: str
    quantity: int
    stop_price: Decimal
    client_order_id: str
    oca_group: str | None = None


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
    oca_group: str | None = None


@dataclass(frozen=True)
class SubmittedOrder:
    """Result of submitting an intent to the broker."""

    broker_order_id: str
    client_order_id: str
    status: str  # "new", "accepted", etc.
    # Bracket order leg IDs — set when entry was submitted with order_class=bracket
    stop_broker_id: str = ""
    target_broker_id: str = ""


@dataclass(frozen=True)
class OrderState:
    """Current broker state of an order."""

    broker_order_id: str
    client_order_id: str
    status: str  # "new", "filled", "canceled", "partially_filled", etc.
    filled_qty: int
    avg_price: Decimal | None
    planned_qty: int = 0  # original ordered quantity (needed for stop coverage checks)
    # Bracket leg broker IDs — populated when the order is a bracket parent
    stop_leg_id: str = ""
    target_leg_id: str = ""
    replaced_by: str = ""  # broker ID of the order that replaced this one (status "replaced")


@dataclass(frozen=True)
class AccountState:
    """Account equity and cash snapshot."""

    id: str
    account_number: str
    equity: Decimal
    cash: Decimal
    buying_power: Decimal = Decimal("0")
    pattern_day_trader: bool = False
    daytrade_count: int = 0
    trading_blocked: bool = False
    account_blocked: bool = False


@dataclass(frozen=True)
class SessionSchedule:
    """Exchange session open/close times in UTC."""

    session_date: date
    open_utc: datetime
    close_utc: datetime


@dataclass
class BreakoutCallback:
    """Explicit context for _on_breakout — replaces the closure pattern.

    The closure `_on_breakout` inside _session_or_collection_branch captures
    `finalized_at`, `executor`, and `session_close` from its enclosing scope.
    This dataclass makes those captures explicit so `_on_breakout` can be a
    top-level function that accepts a BreakoutCallback rather than a closure.

    `finalized_at` uses a mutable list[datetime | None] as a reference cell
    so the callback can observe the value being set AFTER it is registered
    with the stream. Setting finalized_at_ref[0] = dt from the caller is
    visible inside the callback without rebinding the local variable.
    """

    session: ORBSessionState
    executor: Any  # Executor — Any to avoid circular import with execution.base
    session_close: datetime
    finalized_at_ref: list[datetime | None] = field(default_factory=lambda: [None])

    def is_finalized(self) -> bool:
        """True once OR collection is complete and entries are allowed."""
        return self.finalized_at_ref[0] is not None

    def set_finalized(self, dt: datetime) -> None:
        """Call after finalize_candidates() to open the entry window."""
        self.finalized_at_ref[0] = dt

    @property
    def finalized_at(self) -> datetime | None:
        """The finalization timestamp, or None if OR collection is not yet done."""
        return self.finalized_at_ref[0]
