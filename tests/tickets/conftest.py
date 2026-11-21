from datetime import UTC, datetime

import pytest

from app.services import timed_exit_review


@pytest.fixture
def open_session_calendar(monkeypatch):
    """The mock gateway is open even when the suite runs on a weekend.

    Its order/activity timestamps use wall time to exercise live TTL, ordering,
    receipt freshness and durable ownership. Map that timeline onto an actual
    NYSE session for the holding-period calculation, preserving elapsed time.
    """
    wall_origin = datetime.now(UTC)
    exchange_origin = datetime(2026, 11, 20, 10, tzinfo=timed_exit_review.ET)
    offset = exchange_origin.astimezone(UTC) - wall_origin
    real_review = timed_exit_review.review

    def review_on_exchange_clock(first_fill, observed):
        return real_review(first_fill + offset, observed + offset)

    monkeypatch.setattr(timed_exit_review, "review", review_on_exchange_clock)
