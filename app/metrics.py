"""Trading metrics — Prometheus counters and gauges for the ORB strategy.

Imported by orb_worker.py. All metrics use the 'orb_' prefix so they're
easy to filter in Prometheus/Grafana. Gracefully no-ops when
prometheus_client is not installed.
"""

from __future__ import annotations

from typing import Any, Protocol, Self


class _CounterLike(Protocol):
    def labels(self, *labelvalues: Any, **labelkwargs: Any) -> Self: ...
    def inc(self, amount: float = 1) -> None: ...


class _GaugeLike(Protocol):
    def labels(self, *labelvalues: Any, **labelkwargs: Any) -> Self: ...
    def inc(self, amount: float = 1) -> None: ...
    def dec(self, amount: float = 1) -> None: ...
    def set(self, value: float) -> None: ...


# Every path IntelligenceConsumer._get calls (pre-initialised below).
INTEL_ENDPOINTS = (
    "/v1/intelligence",
    "/v1/market-data/catalyst-vetoes",
    "/v1/market-data/eligibility",
    "/v1/market-data/event-calendar",
)

# Declared up front so both the prometheus_client branch and the no-op
# fallback type-check whether or not prometheus_client is importable.
orb_orders_submitted: _CounterLike
orb_fills: _CounterLike
orb_orders_failed: _CounterLike
orb_reconcile_errors: _CounterLike
orb_positions_open: _GaugeLike
orb_session_pnl: _GaugeLike
orb_candidates: _GaugeLike
orb_worker_heartbeat: _GaugeLike
orb_worker_lock_held: _GaugeLike
orb_market_session_active: _GaugeLike
orb_session_errors: _CounterLike
orb_intel_fetch_failures: _CounterLike
# Monthly ETF allocator (role "allocator"; its own /metrics on ALTOGUARDA_ALLOCATOR_METRICS_PORT)
allocator_last_ledger_timestamp: _GaugeLike
allocator_last_rebalance_timestamp: _GaugeLike
allocator_nav_usd: _GaugeLike
allocator_cycle_failures: _CounterLike
allocator_order_failures: _CounterLike

try:
    from prometheus_client import Counter, Gauge

    # Order lifecycle counters
    orb_orders_submitted = Counter(
        "orb_orders_submitted_total",
        "Total orders submitted to Alpaca",
        ["symbol", "order_type"],  # limit/market/bracket
    )
    orb_fills = Counter(
        "orb_fills_total",
        "Total fills received (entry and stop)",
        ["symbol", "fill_type"],  # entry/stop/target/eod
    )
    orb_orders_failed = Counter(
        "orb_orders_failed_total",
        "Total order submission failures",
        ["symbol", "reason"],  # 429/timeout/rejected/etc.
    )

    # Reconciliation health
    orb_reconcile_errors = Counter(
        "orb_reconcile_errors_total",
        "Reconciliation loop errors — spikes indicate monitoring degradation",
    )
    orb_positions_open = Gauge(
        "orb_positions_open",
        "Current number of open (non-terminal) positions this session",
    )

    # Session-level gauges
    orb_session_pnl = Gauge(
        "orb_session_realized_pnl_usd",
        "Cumulative realized P&L for the current session in USD",
    )
    orb_candidates = Gauge(
        "orb_session_candidates",
        "Number of frozen candidates in the current session",
    )

    # Worker liveness and safety (scraped from the worker's own /metrics endpoint)
    orb_worker_heartbeat = Gauge(
        "orb_worker_heartbeat_timestamp_seconds",
        "Unix time of the last healthy worker heartbeat (refreshed every 30 s, day and night)",
    )
    orb_worker_lock_held = Gauge(
        "orb_worker_lock_held",
        "1 while this worker holds the single-instance advisory lock",
    )
    orb_market_session_active = Gauge(
        "orb_market_session_active",
        "1 from pre-market prep until EOD liquidation completes; 0 otherwise",
    )
    orb_session_errors = Counter(
        "orb_session_errors_total",
        "Trading sessions that ended with an unhandled exception",
    )
    orb_intel_fetch_failures = Counter(
        "orb_intel_fetch_failures_total",
        "alt-agi requests that failed (the worker fails open and trades without them)",
        ["endpoint"],
    )

    # Pre-initialise the labelled failure counters at 0 so their series exist before the
    # first failure: Prometheus' increase() cannot see a series' first sample, so the
    # alerts would otherwise miss the very first failure (alt-infra audit 2026-12-20 #8).
    for _ep in INTEL_ENDPOINTS:
        orb_intel_fetch_failures.labels(endpoint=_ep)
    orb_orders_failed.labels(symbol="", reason="none")

    allocator_last_ledger_timestamp = Gauge(
        "allocator_last_ledger_timestamp_seconds",
        "Unix time the allocator last wrote its daily ledger (alert if stale on a trading day)",
    )
    allocator_last_rebalance_timestamp = Gauge(
        "allocator_last_rebalance_timestamp_seconds",
        "Unix time the allocator last submitted a monthly rebalance",
    )
    allocator_nav_usd = Gauge("allocator_nav_usd", "Allocator sleeve NAV at the last daily ledger")
    allocator_cycle_failures = Counter(
        "allocator_cycle_failures_total", "Allocator cycles that raised (retried next poll)"
    )
    allocator_order_failures = Counter(
        "allocator_order_failures_total", "Allocator orders the broker refused or that errored"
    )

except ImportError:
    # prometheus_client not installed — provide no-op stubs so orb_worker
    # can call .inc()/.set() without conditional checks everywhere.

    class _Noop:
        def labels(self, *_: object, **__: object) -> _Noop:
            return self

        def inc(self, *_: object, **__: object) -> None: ...
        def set(self, *_: object, **__: object) -> None: ...
        def dec(self, *_: object, **__: object) -> None: ...

    orb_orders_submitted = _Noop()
    orb_fills = _Noop()
    orb_orders_failed = _Noop()
    orb_reconcile_errors = _Noop()
    orb_positions_open = _Noop()
    orb_worker_heartbeat = _Noop()
    orb_worker_lock_held = _Noop()
    orb_market_session_active = _Noop()
    orb_session_errors = _Noop()
    orb_intel_fetch_failures = _Noop()
    allocator_last_ledger_timestamp = _Noop()
    allocator_last_rebalance_timestamp = _Noop()
    allocator_nav_usd = _Noop()
    allocator_cycle_failures = _Noop()
    allocator_order_failures = _Noop()
    orb_session_pnl = _Noop()
    orb_candidates = _Noop()
