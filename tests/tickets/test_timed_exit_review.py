from datetime import datetime
from decimal import Decimal as D
from zoneinfo import ZoneInfo

import pytest

from app.services.timed_exit_review import review


@pytest.mark.parametrize(
    "state,executed,owned,open_ids,expected",
    [
        ("pending_cancel", 2, 15, [], ("EXIT_STOP_NOT_TERMINAL", 0)),
        ("canceled", 2, 15, [], ("EXIT_REMAINDER_VERIFIED", 15)),
        ("canceled", 2, 17, [], ("EXIT_OWNERSHIP_CONFLICT", 0)),
        ("canceled", 2, 15, ["foreign"], ("EXIT_EXTERNAL_SELL", 0)),
        ("filled", 17, 0, [], ("EXIT_FLAT", 0)),
    ],
)
def test_stop_fill_during_timed_exit_review(state, executed, owned, open_ids, expected):
    from app.services.timed_exit_review import reviewed_remainder

    assert (
        reviewed_remainder(
            filled=D(20),
            owned=D(owned),
            stops=[("a", "filled", D(3), D(3)), ("b", state, D(17), D(executed))],
            open_sells=open_ids,
        )
        == expected
    )


def test_session_twenty_counts_entry_and_respects_short_black_friday():
    et = ZoneInfo("America/New_York")
    fill = datetime(2025, 10, 31, 10, tzinfo=et)
    assert review(fill, datetime(2025, 11, 27, 16, tzinfo=et)) is None
    assert review(fill, datetime(2025, 11, 28, 9, tzinfo=et)) == "SESSION_20_REVIEW_REQUIRED"
    assert review(fill, datetime(2025, 11, 28, 13, tzinfo=et)) == "SESSION_20_OVERDUE"
    with pytest.raises(ValueError):
        review(datetime(2025, 11, 27, 10, tzinfo=et), datetime(2025, 12, 1, 10, tzinfo=et))
