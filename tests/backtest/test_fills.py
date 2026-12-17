"""Tests for backtest/fills.py.

All expected values are hand-computed, not derived from the code under test.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from backtest.fills import (
    buy_limit_fills,
    sell_limit_fills,
    try_exit,
    try_limit_entry,
    try_stop_entry,
)


def _bar(ts: str, o: str, h: str, lo: str, c: str, sym: str = "X") -> dict:
    return {
        "ts": ts,
        "open": Decimal(o),
        "high": Decimal(h),
        "low": Decimal(lo),
        "close": Decimal(c),
        "volume": 100,
        "symbol": sym,
    }


# ---------------------------------------------------------------------------
# Stop entry tests
# ---------------------------------------------------------------------------


def test_long_stop_entry_trigger():
    """Long stop triggers on first bar with high >= or_high + tick."""
    # or_high = 100.00, tick = 0.01, trigger at high >= 100.01
    bars = [
        # high = 100.00 (not >= 100.01)
        _bar("2024-01-02T14:35:00+00:00", "99.50", "100.00", "99.40", "99.80"),
        # high = 100.05 → triggers
        _bar("2024-01-02T14:36:00+00:00", "99.80", "100.05", "99.60", "100.00"),
    ]
    ef = try_stop_entry(bars, "long", Decimal("100.00"), Decimal("99.00"), slippage_ticks=0)
    assert ef.filled is True
    assert ef.bar_ts == "2024-01-02T14:36:00+00:00"
    # fill = max(100.00, 99.80) + 0 slippage = 100.00
    assert ef.price == Decimal("100.00")


def test_long_stop_entry_gap_through():
    """Gap-through: bar.open > or_high → fill at bar.open, not or_high."""
    bars = [
        # open > or_high=100
        _bar("2024-01-02T14:35:00+00:00", "101.50", "102.00", "101.00", "101.80"),
    ]
    ef = try_stop_entry(bars, "long", Decimal("100.00"), Decimal("99.00"), slippage_ticks=0)
    assert ef.filled is True
    # fill = max(100.00, 101.50) = 101.50
    assert ef.price == Decimal("101.50")


def test_long_stop_entry_with_slippage():
    """Slippage adds ticks to fill price."""
    bars = [
        _bar("2024-01-02T14:35:00+00:00", "100.00", "100.05", "99.90", "100.02"),
    ]
    ef = try_stop_entry(bars, "long", Decimal("100.00"), Decimal("99.00"), slippage_ticks=2)
    assert ef.filled is True
    # fill = max(100.00, 100.00) + 2 * 0.01 = 100.02
    assert ef.price == Decimal("100.02")


def test_short_stop_entry_trigger():
    """Short stop triggers on first bar with low <= or_low - tick."""
    # or_low = 50.00, tick = 0.01, trigger at low <= 49.99
    bars = [
        # low = 50.00 (not <= 49.99)
        _bar("2024-01-02T14:35:00+00:00", "50.20", "50.30", "50.00", "50.10"),
        # low = 49.95 → triggers
        _bar("2024-01-02T14:36:00+00:00", "50.00", "50.10", "49.95", "50.05"),
    ]
    ef = try_stop_entry(bars, "short", Decimal("51.00"), Decimal("50.00"), slippage_ticks=0)
    assert ef.filled is True
    assert ef.bar_ts == "2024-01-02T14:36:00+00:00"
    # fill = min(50.00, 50.00) = 50.00
    assert ef.price == Decimal("50.00")


def test_no_trigger_returns_no_fill():
    bars = [
        # never reaches 100.01
        _bar("2024-01-02T14:35:00+00:00", "99.00", "99.80", "98.80", "99.50"),
    ]
    ef = try_stop_entry(bars, "long", Decimal("100.00"), Decimal("99.00"), slippage_ticks=0)
    assert ef.filled is False
    assert ef.rejection_reason == "NO_TRIGGER"


def test_entry_cutoff_stops_entries():
    """No entry after cutoff timestamp."""
    bars = [
        _bar("2024-01-02T20:00:00+00:00", "100.00", "100.05", "99.90", "100.02"),
    ]
    ef = try_stop_entry(
        bars, "long", Decimal("100.00"), Decimal("99.00"), slippage_ticks=0,
        entry_cutoff_ts="2024-01-02T19:00:00+00:00",
    )
    assert ef.filled is False
    assert ef.rejection_reason == "ENTRY_CUTOFF"


# ---------------------------------------------------------------------------
# Exit tests
# ---------------------------------------------------------------------------

_ENTRY_TS = "2024-01-02T15:00:00+00:00"
_ENTRY_BAR = _bar(_ENTRY_TS, "100.00", "100.50", "99.80", "100.20")
_EOD_TS = "2024-01-02T20:55:00+00:00"


def _make_exit_bars(*bars_tuples: tuple) -> list[dict]:
    return [_bar(ts, o, h, lo, c) for ts, o, h, lo, c in bars_tuples]


def test_stop_hit():
    """Stop hit on first bar with low <= stop."""
    # entry=100.00, stop=98.00
    bars = _make_exit_bars(
        ("2024-01-02T15:01:00+00:00", "99.50", "100.00", "97.80", "99.00"),  # low=97.80 <= 98.00
    )
    xf = try_exit(
        bars=bars, side="long", entry_bar_ts=_ENTRY_TS, entry_bar=_ENTRY_BAR,
        entry_price=Decimal("100.00"), stop=Decimal("98.00"), target=None,
        breakeven_at_r=None, eod_ts=_EOD_TS, eod_exit_at_close=False, slippage_ticks_exit=0,
    )
    assert xf.exit_reason == "STOP"
    # fill = min(98.00, 99.50) - 0 = 98.00
    assert xf.exit_price == Decimal("98.00")


def test_stop_gap_through():
    """Stop gaps through: bar.open < stop → fill at bar.open."""
    bars = _make_exit_bars(
        ("2024-01-02T15:01:00+00:00", "96.00", "97.00", "95.00", "96.50"),  # opens below stop=98
    )
    xf = try_exit(
        bars=bars, side="long", entry_bar_ts=_ENTRY_TS, entry_bar=_ENTRY_BAR,
        entry_price=Decimal("100.00"), stop=Decimal("98.00"), target=None,
        breakeven_at_r=None, eod_ts=_EOD_TS, eod_exit_at_close=False, slippage_ticks_exit=0,
    )
    assert xf.exit_reason == "STOP"
    # fill = min(98.00, 96.00) = 96.00
    assert xf.exit_price == Decimal("96.00")


def test_target_hit():
    """Target hit: bar.high >= target."""
    bars = _make_exit_bars(
        ("2024-01-02T15:01:00+00:00", "101.00", "104.00", "100.80", "103.00"),
    )
    xf = try_exit(
        bars=bars, side="long", entry_bar_ts=_ENTRY_TS, entry_bar=_ENTRY_BAR,
        entry_price=Decimal("100.00"), stop=Decimal("98.00"), target=Decimal("104.00"),
        breakeven_at_r=None, eod_ts=_EOD_TS, eod_exit_at_close=False, slippage_ticks_exit=0,
    )
    assert xf.exit_reason == "TARGET"
    # fill = max(104.00, 101.00) = 104.00 (limit)
    assert xf.exit_price == Decimal("104.00")


def test_same_bar_stop_wins_over_target():
    """When stop and target both hit in the same bar, stop wins (conservative)."""
    bars = _make_exit_bars(
        # low=97.00 <= stop=98 AND high=105 >= target=104 → stop wins
        ("2024-01-02T15:01:00+00:00", "100.00", "105.00", "97.00", "101.00"),
    )
    xf = try_exit(
        bars=bars, side="long", entry_bar_ts=_ENTRY_TS, entry_bar=_ENTRY_BAR,
        entry_price=Decimal("100.00"), stop=Decimal("98.00"), target=Decimal("104.00"),
        breakeven_at_r=None, eod_ts=_EOD_TS, eod_exit_at_close=False, slippage_ticks_exit=0,
    )
    assert xf.exit_reason == "STOP"
    assert xf.same_bar_ambiguity is True


def test_same_bar_stop_rule_on_entry_bar():
    """If the entry bar's low <= stop, stop is taken immediately (same-bar rule)."""
    # Entry bar low = 97.50, stop = 98.00 → stop hit in entry bar
    entry_bar_low = _bar(_ENTRY_TS, "100.00", "100.50", "97.50", "100.20")
    xf = try_exit(
        bars=[], side="long", entry_bar_ts=_ENTRY_TS, entry_bar=entry_bar_low,
        entry_price=Decimal("100.00"), stop=Decimal("98.00"), target=None,
        breakeven_at_r=None, eod_ts=_EOD_TS, eod_exit_at_close=False, slippage_ticks_exit=0,
    )
    assert xf.exit_reason == "STOP"
    # fill = min(98.00, 100.00) = 98.00
    assert xf.exit_price == Decimal("98.00")


def test_eod_exit_at_close_uses_last_bar_close():
    """eod_exit_at_close=True: exit at close of last bar."""
    bars = _make_exit_bars(
        ("2024-01-02T15:01:00+00:00", "100.50", "101.00", "100.00", "100.80"),
        # last bar close = 101.00
        ("2024-01-02T15:02:00+00:00", "100.80", "101.20", "100.60", "101.00"),
    )
    xf = try_exit(
        bars=bars, side="long", entry_bar_ts=_ENTRY_TS, entry_bar=_ENTRY_BAR,
        entry_price=Decimal("100.00"), stop=Decimal("98.00"), target=None,
        breakeven_at_r=None, eod_ts=_EOD_TS, eod_exit_at_close=True, slippage_ticks_exit=0,
    )
    assert xf.exit_reason == "EOD"
    assert xf.exit_price == Decimal("101.00")


def test_eod_exit_at_bar_open():
    """eod_exit_at_close=False: exit at open of bar >= eod_ts."""
    bars = _make_exit_bars(
        ("2024-01-02T15:01:00+00:00", "100.50", "101.00", "100.00", "100.80"),
        ("2024-01-02T20:55:00+00:00", "100.90", "101.00", "100.70", "101.00"),  # = eod_ts
    )
    xf = try_exit(
        bars=bars, side="long", entry_bar_ts=_ENTRY_TS, entry_bar=_ENTRY_BAR,
        entry_price=Decimal("100.00"), stop=Decimal("98.00"), target=None,
        breakeven_at_r=None, eod_ts="2024-01-02T20:55:00+00:00", eod_exit_at_close=False,
        slippage_ticks_exit=0,
    )
    assert xf.exit_reason == "EOD"
    # fill = open of eod bar = 100.90 (no slippage)
    assert xf.exit_price == Decimal("100.90")


def test_exit_slippage_applied():
    """Exit slippage reduces fill price for long exits."""
    bars = _make_exit_bars(
        ("2024-01-02T15:01:00+00:00", "99.00", "99.50", "97.50", "99.00"),  # stop hit
    )
    xf = try_exit(
        bars=bars, side="long", entry_bar_ts=_ENTRY_TS, entry_bar=_ENTRY_BAR,
        entry_price=Decimal("100.00"), stop=Decimal("98.00"), target=None,
        breakeven_at_r=None, eod_ts=_EOD_TS, eod_exit_at_close=False, slippage_ticks_exit=1,
    )
    # fill = min(98.00, 99.00) - 1 tick = 98.00 - 0.01 = 97.99
    assert xf.exit_price == Decimal("97.99")


def test_short_stop_exit():
    """Short stop: bar.high >= stop → fill at max(stop, bar.open) + slippage."""
    bars = _make_exit_bars(
        ("2024-01-02T15:01:00+00:00", "50.20", "52.00", "50.00", "51.50"),  # high >= stop=51.00
    )
    xf = try_exit(
        bars=bars, side="short", entry_bar_ts=_ENTRY_TS,
        entry_bar=_bar(_ENTRY_TS, "51.00", "51.50", "50.80", "51.20"),
        entry_price=Decimal("51.00"), stop=Decimal("51.00"), target=None,
        breakeven_at_r=None, eod_ts=_EOD_TS, eod_exit_at_close=False, slippage_ticks_exit=0,
    )
    # Same-bar: entry_bar high=51.50 >= stop=51.00 → hits in entry bar
    assert xf.exit_reason == "STOP"


# ---------------------------------------------------------------------------
# Contract v1.6 brackets: fill_mode (touch | through) and exit_order
# (stop_first | target_first). Entry 100.00, stop 99.00 (1R = 1.00).
# ---------------------------------------------------------------------------


_E = "2024-01-02T14:40:00+00:00"  # entry bar
_ENTRY_BAR = _bar(_E, "100.00", "100.05", "99.95", "100.00")


def _x(bars: list[dict], *, target: str | None = None, be: str | None = None,
       entry_bar: dict | None = None, **kw: object):
    return try_exit(
        bars=bars, side="long", entry_bar_ts=_E, entry_bar=entry_bar or _ENTRY_BAR,
        entry_price=Decimal("100.00"), stop=Decimal("99.00"),
        target=Decimal(target) if target else None,
        breakeven_at_r=Decimal(be) if be else None,
        eod_ts="2024-01-02T20:45:00+00:00", eod_exit_at_close=False,
        slippage_ticks_exit=0, **kw)


def _b(m: int, o: str, h: str, lo: str, c: str) -> dict:
    return _bar(f"2024-01-02T14:{41 + m:02d}:00+00:00", o, h, lo, c)


def test_limit_fill_predicates_touch_vs_through():
    lim = Decimal("50.05")
    assert buy_limit_fills(Decimal("50.05"), lim) and buy_limit_fills(Decimal("50.05"), lim,
                                                                       "touch")
    assert not buy_limit_fills(Decimal("50.05"), lim, "through")
    assert buy_limit_fills(Decimal("50.04"), lim, "through")
    assert sell_limit_fills(Decimal("102.00"), Decimal("102.00"))
    assert not sell_limit_fills(Decimal("102.00"), Decimal("102.00"), "through")
    assert sell_limit_fills(Decimal("102.01"), Decimal("102.00"), "through")
    # sub-dollar tick
    assert buy_limit_fills(Decimal("0.4999"), Decimal("0.5000"), "through")
    assert not buy_limit_fills(Decimal("0.5000"), Decimal("0.5000"), "through")


def test_limit_entry_touch_vs_through():
    bars = [_bar("2024-01-02T14:36:00+00:00", "50.20", "50.30", "50.05", "50.10"),
            _bar("2024-01-02T14:37:00+00:00", "50.10", "50.12", "50.04", "50.06")]
    touch = try_limit_entry(bars, "long", Decimal("50.05"), "2024-01-02T14:46:00+00:00")
    thru = try_limit_entry(bars, "long", Decimal("50.05"), "2024-01-02T14:46:00+00:00",
                           fill_mode="through")
    assert touch.bar_ts == "2024-01-02T14:36:00+00:00" and touch.price == Decimal("50.05")
    assert thru.bar_ts == "2024-01-02T14:37:00+00:00" and thru.price == Decimal("50.05")


def test_target_touch_fills_only_in_touch_mode():
    bars = [_b(0, "100.50", "102.00", "100.40", "101.50"),   # high == target
            _b(1, "101.50", "102.01", "101.40", "101.90")]   # one tick through
    assert _x(bars, target="102.00").exit_ts == bars[0]["ts"]
    xf = _x(bars, target="102.00", fill_mode="through")
    assert (xf.exit_reason, xf.exit_ts, xf.exit_price) == ("TARGET", bars[1]["ts"],
                                                          Decimal("102.00"))


def test_stop_and_target_same_bar_follow_exit_order():
    bars = [_b(0, "100.50", "102.50", "98.90", "100.00")]
    sf = _x(bars, target="102.00")
    tf = _x(bars, target="102.00", exit_order="target_first")
    assert (sf.exit_reason, sf.exit_price, sf.same_bar_ambiguity) == ("STOP", Decimal("99.00"),
                                                                      True)
    assert (tf.exit_reason, tf.exit_price, tf.same_bar_ambiguity) == ("TARGET",
                                                                      Decimal("102.00"), True)


def test_breakeven_vs_original_stop_same_bar():
    """High reaches the 1R trigger (101.00) and low the original stop in one bar:
    stop_first -> -1R at the stop; target_first -> trigger first, stopped at entry."""
    bars = [_b(0, "100.20", "101.20", "98.80", "99.50")]
    sf = _x(bars, be="1.0")
    tf = _x(bars, be="1.0", exit_order="target_first")
    assert (sf.exit_reason, sf.exit_price) == ("STOP", Decimal("99.00"))
    assert (tf.exit_reason, tf.exit_price) == ("STOP", Decimal("100.00"))
    assert sf.same_bar_ambiguity and tf.same_bar_ambiguity


def test_breakeven_trigger_reading_per_exit_order():
    """A wick above the 1R trigger that closes below it, then a dip below entry:
    target_first arms breakeven on the wick and is stopped at entry on the dip;
    stop_first needs a close at/above the trigger, so the original stop stays."""
    bars = [_b(0, "100.20", "101.20", "100.10", "100.60"),    # wick to 101.20, close 100.60
            _b(1, "100.60", "100.70", "99.50", "99.80"),      # dip below entry
            _b(2, "99.80", "99.90", "98.90", "99.00")]        # original stop
    tf = _x(bars, be="1.0", exit_order="target_first")
    sf = _x(bars, be="1.0")
    assert (tf.exit_ts, tf.exit_price) == (bars[1]["ts"], Decimal("100.00"))
    assert (sf.exit_ts, sf.exit_price) == (bars[2]["ts"], Decimal("99.00"))
    # a CLOSE at/above the trigger arms breakeven in stop_first from the next bar
    closes = [_b(0, "100.20", "101.20", "100.10", "101.05"),
              _b(1, "101.00", "101.10", "99.50", "99.80")]
    sf2 = _x(closes, be="1.0")
    assert (sf2.exit_ts, sf2.exit_price) == (closes[1]["ts"], Decimal("100.00"))


def test_target_in_entry_bar_only_when_target_first():
    eb = _bar(_E, "100.00", "102.10", "99.95", "101.00")
    later = [_b(0, "101.00", "101.20", "98.50", "99.00")]
    assert _x(later, target="102.00", entry_bar=eb).exit_reason == "STOP"
    xf = _x(later, target="102.00", entry_bar=eb, exit_order="target_first")
    assert (xf.exit_reason, xf.exit_ts, xf.exit_price) == ("TARGET", _E, Decimal("102.00"))


def test_defaults_are_touch_and_stop_first():
    bars = [_b(0, "100.50", "102.50", "98.90", "100.00")]
    assert _x(bars, target="102.00") == _x(bars, target="102.00", fill_mode="touch",
                                           exit_order="stop_first")


def test_invalid_bracket_values_rejected():
    with pytest.raises(ValueError, match="fill_mode"):
        _x([], fill_mode="queue")
    with pytest.raises(ValueError, match="exit_order"):
        _x([], exit_order="random")


def test_breakeven_stop_rounds_like_live_stop_tick():
    """Live moves the stop to orb_stops._stop_tick(avg_entry): rounded UP to the tick."""
    from app.orb_stops import _stop_tick  # noqa: PLC0415

    from backtest.fills import breakeven_stop  # noqa: PLC0415
    for px in ("100.004", "100.00", "50.0451", "0.50005", "12.3456"):
        assert breakeven_stop(Decimal(px)) == _stop_tick(Decimal(px)), px
    assert breakeven_stop(Decimal("100.004")) == Decimal("100.01")
    assert breakeven_stop(Decimal("100.004"), long=False) == Decimal("100.00")
    # an unrounded entry (slippage) moves the stop to the next cent above it
    eb = _bar(_E, "100.004", "100.05", "99.95", "100.00")
    bars = [_b(0, "100.20", "101.20", "100.10", "100.60"),   # wick arms (target_first)
            _b(1, "100.60", "100.70", "100.005", "100.30")]  # low under 100.01
    xf = try_exit(bars=bars, side="long", entry_bar_ts=_E, entry_bar=eb,
                  entry_price=Decimal("100.004"), stop=Decimal("99.00"), target=None,
                  breakeven_at_r=Decimal("1.0"), eod_ts="2024-01-02T20:45:00+00:00",
                  eod_exit_at_close=False, slippage_ticks_exit=0, exit_order="target_first")
    assert (xf.exit_ts, xf.exit_price) == (bars[1]["ts"], Decimal("100.01"))


def test_breakeven_stop_first_needs_the_bid_a_tick_above_the_trigger():
    """stop_first: the bid is read one tick under the close (live triggers on the bid)."""
    at = [_b(0, "100.20", "101.20", "100.10", "101.00"),   # close == trigger: bid below
          _b(1, "101.00", "101.10", "99.50", "99.80"),
          _b(2, "99.80", "99.90", "98.90", "99.00")]
    assert _x(at, be="1.0").exit_price == Decimal("99.00")   # never armed
    above = [_b(0, "100.20", "101.20", "100.10", "101.01"), *at[1:]]
    assert _x(above, be="1.0").exit_price == Decimal("100.00")
