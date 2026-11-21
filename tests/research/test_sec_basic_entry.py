from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from app.research.sec_basic_entry import evaluate, window
from app.services.strategy_execution_policy import ProtectedEntry


def test_basic_window_sources_and_bounds():
    start = datetime(2022, 7, 5, 13, 30, tzinfo=UTC)
    session = start, start + timedelta(hours=6, minutes=30)
    due, end = window(session)
    entry = ProtectedEntry(D(102), D(96))
    t = dict(x="N", c=["O"], t=start.isoformat(), p=101, s=10)
    q = dict(bx="V", ax="V", bp=100, ap=101, bs=1, **{"as": 1}, c=["R"], t=due.isoformat())

    def result(now=due, tape=None, quote=q):
        return evaluate(session, now, "N", [t] if tape is None else tape, quote, entry)

    assert result() == "PRICE_CHECK_PASSED"
    assert result(start) == result(end) == "OUTSIDE_BASIC_WINDOW"
    assert result(due + timedelta(seconds=11)) == "IEX_QUOTE_UNCONFIRMED"
    assert result(quote=q | dict(ax="N")) == "IEX_QUOTE_UNCONFIRMED"
    assert result(tape=[t | dict(x="V")]) == "PRIMARY_OPEN_UNKNOWN"
    assert result(tape=[t, t | dict(p=102)]) == "PRIMARY_OPEN_UNKNOWN"
    assert result(quote=q | dict(ap=103)) == "PRICE_CHECK_BLOCKED"
    assert result(quote=q | dict(bp=95)) == "PRICE_CHECK_BLOCKED"
