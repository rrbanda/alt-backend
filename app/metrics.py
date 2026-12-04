"""Trading metrics — Prometheus counters and gauges for the ORB strategy.

Imported by orb_worker.py. All metrics use the 'orb_' prefix so they're
easy to filter in Prometheus/Grafana. Gracefully no-ops when
prometheus_client is not installed.
"""
from __future__ import annotations

try:
    from prometheus_client import Counter, Gauge, Histogram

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

    # Latency
    orb_entry_latency = Histogram(
        "orb_entry_latency_seconds",
        "Time from breakout signal to order submitted",
        buckets=[0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0],
    )

    METRICS_AVAILABLE = True

except ImportError:
    # prometheus_client not installed — provide no-op stubs so orb_worker
    # can call .inc()/.set()/.observe() without conditional checks everywhere.

    class _Noop:  # type: ignore[no-untyped-def]
        def labels(self, **_):  # noqa: ANN001, ANN201
            return self

        def inc(self, *_, **__): ...  # noqa: ANN001
        def set(self, *_, **__): ...  # noqa: ANN001
        def observe(self, *_, **__): ...  # noqa: ANN001

    orb_orders_submitted = _Noop()  # type: ignore[assignment]
    orb_fills = _Noop()  # type: ignore[assignment]
    orb_orders_failed = _Noop()  # type: ignore[assignment]
    orb_reconcile_errors = _Noop()  # type: ignore[assignment]
    orb_positions_open = _Noop()  # type: ignore[assignment]
    orb_session_pnl = _Noop()  # type: ignore[assignment]
    orb_candidates = _Noop()  # type: ignore[assignment]
    orb_entry_latency = _Noop()  # type: ignore[assignment]

    METRICS_AVAILABLE = False
