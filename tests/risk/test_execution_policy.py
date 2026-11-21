from decimal import Decimal as D

import pytest

from app.services.strategy_execution_policy import (
    ProtectedEntry,
    bounded_entry,
    decide_exit,
    size_limits,
    within_bounds,
)


def test_t1_t2_budget_and_no_tick_rounding_outward():
    # Supplied signed T1 bound vs separately derived non-cent tick bound.
    order = ProtectedEntry(D("83.03"), D("75.80"))
    book = dict(cash=D("72000"), risk=D("360"), fees=D("0"), heat=D("1000"))
    assert min(size_limits(order, sector=D("10000"), **book).values()) == 49
    caps = size_limits(order, sector=D("1660.60"), **book)
    assert min(caps.values()) == caps["SECTOR"] == 20
    assert not within_bounds(order, D("83.04"), D("82.00"), D("82.02"))
    assert not within_bounds(order, D("82"), D("75.80"), D("82"))
    derived = bounded_entry(D("81.40"), D("2"), gap=D(".02"), multiple=D(2), tick=D(".05"))
    assert derived.limit == D("83.00") and derived.stop == D("77.40")


def test_x5_partial_stop_cannot_authorize_competing_timed_exit():
    args = dict(session_number=20, at_close=True, stop_triggered=False)
    assert decide_exit(owned=D(12), other_sell_units=D(12), **args).units == 0
    assert decide_exit(owned=D(12), other_sell_units=None, **args).units == 0
    assert decide_exit(owned=D(12), other_sell_units=D(0), **args).units == 12
    assert decide_exit(owned=D(0), other_sell_units=D(0), **args).reason == "FLAT"
    assert (
        decide_exit(
            owned=D(12),
            other_sell_units=D(0),
            session_number=21,
            at_close=False,
            stop_triggered=False,
        ).reason
        == "OVERDUE_REVIEW"
    )


@pytest.mark.parametrize("parent,child", [("GTC", "GTC"), ("DAY", "DAY")])
def test_no_mode_specific_repricing_or_retiming(parent, child):
    with pytest.raises(ValueError):
        ProtectedEntry(D("10"), D("9"), parent, child)
