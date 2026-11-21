from datetime import UTC, datetime, timedelta

from scripts.replay_day_opportunities import grid


def test_replay_cannot_borrow_future_membership_or_an_unfinished_exit_window():
    op = datetime(2026, 11, 20, 14, 30, tzinfo=UTC)
    cl = op + timedelta(hours=6, minutes=30)
    captured = op + timedelta(minutes=17, seconds=13)
    first = op + timedelta(minutes=18, seconds=1)
    end = first + timedelta(minutes=15, seconds=12)
    assert list(grid(captured, op, cl, end - timedelta(microseconds=1))) == []
    assert list(grid(captured, op, cl, end)) == [first]


def test_early_close_leaves_full_quote_horizon():
    op = datetime(2026, 11, 27, 14, 30, tzinfo=UTC)
    cl = op + timedelta(hours=3, minutes=30)
    slots = list(grid(op, op, cl, cl + timedelta(hours=2)))
    assert slots[0] == op + timedelta(minutes=16, seconds=1)
    assert slots[-1] + timedelta(minutes=15, seconds=12) <= cl
