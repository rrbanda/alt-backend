from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from app.services.strategy_comparison import mark


def test_costed_entry_excludes_predecision_and_expiry_and_honors_gross_cap():
    t = datetime(2026, 11, 20, 15, tzinfo=UTC)
    d = timedelta(seconds=1)
    end = t + 8 * d
    h = t + 900 * d
    q = lambda stamp, ask: (stamp, D("99.95"), D(ask))
    entry = [q(t, "90"), q(t + d, "100"), q(t + 2 * d, "99.99"), q(end, "90")]
    exits = [(h, D("101.00"), D("101.04"))]
    baseline = mark(t, end, D(100), entry, exits, h, h + 10 * d)
    assert baseline["entryUsd"] == "100.00" and baseline["netPnlUsd"] == "0.97"
    # Later Hermes decision misses the exact same opportunity.
    assert (
        mark(t + 2 * d, end, D(100), entry, exits, h, h + 10 * d)["state"]
        == "ENTRY_QUOTES_UNAVAILABLE"
    )
    assert mark(t, end, D("99.98"), entry, exits, h, h + 10 * d)["state"] == "MISSED_LIMIT"
    assert mark(t, end, D(100), entry, [], h, h + 10 * d)["state"] == "EXIT_QUOTES_UNAVAILABLE"
