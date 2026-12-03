"""Tests for app/research/alt_orb.py — ALT-ORB-01 signal module."""

import hashlib
from datetime import date, datetime, timezone, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from app.research.alt_orb import (
    ID,
    VERSION,
    FEED_IEX,
    atr14,
    config,
    entry_cutoff_time,
    entry_limit_price,
    eod_liquidation_time,
    is_breakout,
    is_entry_eligible,
    opening_range,
    rank_candidates,
    rvol,
    signal_id,
    stop_reference_price,
    tick_round_down,
)

UTC = timezone.utc


# ── Helpers ──────────────────────────────────────────────────────────────────

def _bar(open_, high, low, close, volume=100_000):
    return SimpleNamespace(open=D(str(open_)), high=D(str(high)),
                           low=D(str(low)), close=D(str(close)), volume=volume)


def _daily_bar(high, low, close):
    """Daily bar for ATR calculation."""
    return SimpleNamespace(high=D(str(high)), low=D(str(low)), close=D(str(close)))


def _tbar(ts_utc: datetime, open_, high, low, close, volume=100_000):
    """Timestamped intraday bar."""
    return SimpleNamespace(open=D(str(open_)), high=D(str(high)), low=D(str(low)),
                           close=D(str(close)), volume=volume, timestamp=ts_utc)


def _trade(ts_utc: datetime, price, size=1_000):
    return SimpleNamespace(price=D(str(price)), size=size, timestamp=ts_utc)


# 09:30 ET = 14:30 UTC (EST) / 13:30 UTC (EDT)
# Tests use EST offset (UTC-5): 09:30 ET = 14:30 UTC
_OR_OPEN_UTC = datetime(2024, 1, 2, 14, 30, 0, tzinfo=UTC)   # 09:30 ET
_OR_MID_UTC  = datetime(2024, 1, 2, 14, 32, 0, tzinfo=UTC)   # 09:32 ET
_OR_END_UTC  = datetime(2024, 1, 2, 14, 35, 0, tzinfo=UTC)   # 09:35 ET (excluded)
_POST_OR_UTC = datetime(2024, 1, 2, 14, 36, 0, tzinfo=UTC)   # 09:36 ET
_CLOSE_UTC   = datetime(2024, 1, 2, 21,  0, 0, tzinfo=UTC)   # 16:00 ET
_FIN_UTC     = datetime(2024, 1, 2, 14, 35, 30, tzinfo=UTC)  # 09:35:30 ET


# ── config() ─────────────────────────────────────────────────────────────────

def test_config_has_required_keys():
    cfg = config()
    assert cfg["id"] == ID
    assert cfg["version"] == VERSION
    assert "digest" in cfg
    assert "rules" in cfg


def test_config_digest_is_valid_sha256():
    cfg = config()
    assert len(cfg["digest"]) == 64
    int(cfg["digest"], 16)  # must be valid hex


def test_config_digest_stable():
    assert config()["digest"] == config()["digest"]


def test_config_has_rule_manifest():
    cfg = config()
    assert "stop_atr_multiple" in cfg["rules"]
    assert "rvol_threshold" in cfg["rules"]
    assert cfg["rules"]["candidate_count"]["value"] == "20"


# ── tick_round_down() ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("price,expected", [
    ("100.123", "100.12"),
    ("100.129", "100.12"),
    ("1.00",    "1.00"),
    ("0.9999",  "0.9999"),
    ("0.56789", "0.5678"),
    ("0.99999", "0.9999"),
])
def test_tick_round_down(price, expected):
    assert tick_round_down(D(price)) == D(expected)


def test_tick_round_down_negative_raises():
    with pytest.raises(ValueError):
        tick_round_down(D("-1"))


def test_tick_round_down_zero_raises():
    with pytest.raises(ValueError):
        tick_round_down(D("0"))


def test_tick_round_down_requires_decimal():
    with pytest.raises(TypeError):
        tick_round_down(100.12)  # float not allowed


# ── atr14() ──────────────────────────────────────────────────────────────────

def _flat_bars(n, price="10"):
    return [_daily_bar(price, price, price)] * n


def _unit_bars(n):
    """Each bar has TR=1: high=11, low=10, prev_close=10."""
    return [_daily_bar("11", "10", "10")] * n


def test_atr14_flat_bars_returns_zero():
    bars = _flat_bars(15)
    result = atr14(bars)
    assert result == D("0")


def test_atr14_unit_tr_returns_one():
    bars = _unit_bars(15)
    result = atr14(bars)
    assert result == D("1")


def test_atr14_returns_decimal():
    bars = _unit_bars(15)
    assert isinstance(atr14(bars), D)


def test_atr14_raises_on_fewer_than_15_bars():
    with pytest.raises(ValueError, match="15"):
        atr14(_flat_bars(14))


def test_atr14_raises_on_zero_bars():
    with pytest.raises(ValueError):
        atr14([])


def test_atr14_wilder_smoothing_converges():
    """With variable TRs, Wilder smoothing should produce a value between min and max TR."""
    import random
    random.seed(42)
    bars = []
    prev_close = D("100")
    for _ in range(30):
        h = prev_close + D(str(round(random.uniform(0.5, 2.0), 2)))
        l = prev_close - D(str(round(random.uniform(0.5, 2.0), 2)))
        c = (h + l) / 2
        bars.append(_daily_bar(str(h), str(l), str(c)))
        prev_close = c
    result = atr14(bars)
    assert result > 0
    assert isinstance(result, D)


def test_atr14_raises_on_invalid_ohlc():
    bars = _flat_bars(15)
    # Replace one bar with high < low
    bad = SimpleNamespace(high=D("9"), low=D("10"), close=D("10"))
    bars[5] = bad
    with pytest.raises(ValueError):
        atr14(bars)


def test_atr14_minimum_bars_exactly_15():
    bars = _unit_bars(15)
    result = atr14(bars)
    assert result == D("1")


# ── opening_range() ───────────────────────────────────────────────────────────

def test_opening_range_bar_input_basic():
    b1 = _tbar(_OR_OPEN_UTC, 10, 11, 9, 10.5, 1000)
    b2 = _tbar(_OR_MID_UTC,  10.5, 12, 10, 11, 2000)
    snap = opening_range([b1, b2])
    assert snap is not None
    assert snap["or_open"]   == D("10")
    assert snap["or_close"]  == D("11")
    assert snap["or_high"]   == D("12")
    assert snap["or_low"]    == D("9")
    assert snap["or_volume"] == 3000


def test_opening_range_bullish():
    b = _tbar(_OR_OPEN_UTC, 10, 11, 9, 10.5, 1000)
    snap = opening_range([b])
    assert snap["is_bullish"] is True


def test_opening_range_bearish():
    b = _tbar(_OR_OPEN_UTC, 10.5, 11, 9, 10, 1000)
    snap = opening_range([b])
    assert snap["is_bullish"] is False


def test_opening_range_doji():
    b = _tbar(_OR_OPEN_UTC, 10, 11, 9, 10, 1000)
    snap = opening_range([b])
    assert snap["is_bullish"] is False  # close == open → not bullish


def test_opening_range_excludes_bars_outside_window():
    # 09:35 ET = excluded (window is [09:30, 09:35))
    b_late = _tbar(_OR_END_UTC, 15, 16, 14, 15, 500)
    assert opening_range([b_late]) is None


def test_opening_range_excludes_post_or_bars():
    b_post = _tbar(_POST_OR_UTC, 15, 16, 14, 15, 500)
    assert opening_range([b_post]) is None


def test_opening_range_none_on_empty():
    assert opening_range([]) is None


def test_opening_range_mixed_in_and_out_window():
    b_in  = _tbar(_OR_OPEN_UTC, 10, 11, 9, 10.5, 1000)
    b_out = _tbar(_OR_END_UTC,  15, 16, 14, 15,   500)  # excluded
    snap = opening_range([b_in, b_out])
    assert snap is not None
    assert snap["or_volume"] == 1000  # only in-window volume


def test_opening_range_trade_input():
    t1 = _trade(_OR_OPEN_UTC, 10.00, 500)
    t2 = _trade(_OR_MID_UTC,  10.50, 300)
    t3 = _trade(_OR_MID_UTC,  10.25, 200)
    snap = opening_range([t1, t2, t3])
    assert snap is not None
    assert snap["or_open"]   == D("10.00")  # first trade price
    assert snap["or_close"]  == D("10.25")  # last trade price (sorted by time, t2 and t3 same time)
    assert snap["or_high"]   == D("10.50")
    assert snap["or_low"]    == D("10.00")
    assert snap["or_volume"] == 1000


def test_opening_range_raises_on_unknown_type():
    bad = SimpleNamespace(unknown_field=1, timestamp=_OR_OPEN_UTC)
    with pytest.raises(ValueError):
        opening_range([bad])


# ── rvol() ────────────────────────────────────────────────────────────────────

def test_rvol_normal():
    baseline = [1000] * 14
    result = rvol(1500, baseline)
    assert result == D("1.5")


def test_rvol_exactly_one():
    baseline = [1000] * 14
    assert rvol(1000, baseline) == D("1")


def test_rvol_fewer_than_14_returns_none():
    assert rvol(1000, [1000] * 13) is None


def test_rvol_exactly_14_works():
    result = rvol(2000, [1000] * 14)
    assert result == D("2")


def test_rvol_none_in_baseline_returns_none():
    baseline = [None] + [1000] * 13
    assert rvol(1000, baseline) is None


def test_rvol_zero_denominator_returns_none():
    assert rvol(1000, [0] * 14) is None


def test_rvol_uses_last_14():
    # 15 entries: first is 0, last 14 are 1000 → should still work
    baseline = [0] + [1000] * 14
    result = rvol(2000, baseline)
    assert result == D("2")  # last 14 are all 1000


def test_rvol_negative_baseline_raises():
    with pytest.raises(ValueError):
        rvol(1000, [-100] + [1000] * 13)


# ── rank_candidates() ─────────────────────────────────────────────────────────

def _make_cand(symbol, asset_id, rv):
    return {"symbol": symbol, "asset_id": asset_id, "rvol": D(str(rv)) if rv is not None else None}


def test_rank_candidates_top20_selection():
    cands = [_make_cand(f"S{i:02d}", f"a{i:02d}", 1.0 + i * 0.1) for i in range(25)]
    ranked = rank_candidates(cands)
    assert len(ranked) == 20
    assert ranked[0]["symbol"] == "S24"  # highest rvol


def test_rank_candidates_excludes_below_threshold():
    # Threshold is 1.0 (Zarattini 2024 paper value, restored from ALT_ADAPTATION of 1.5).
    # NVDA at exactly 1.0 now passes (≥ 1.0); TSLA at 0.5 is excluded (< 1.0).
    cands = [
        _make_cand("AAPL", "a1", 3.0),
        _make_cand("TSLA", "a2", 0.5),   # below 1.0 → excluded
        _make_cand("NVDA", "a3", 1.0),   # exactly 1.0 → included (matches paper threshold)
        _make_cand("MSFT", "a4", 1.5),   # above 1.0 → included
    ]
    ranked = rank_candidates(cands)
    assert len(ranked) == 3
    symbols = [c["symbol"] for c in ranked]
    assert "TSLA" not in symbols
    assert "NVDA" in symbols
    assert "MSFT" in symbols
    assert "AAPL" in symbols


def test_rank_candidates_excludes_none_rvol():
    cands = [
        _make_cand("AAPL", "a1", 3.0),
        _make_cand("TSLA", "a2", None),  # missing
    ]
    ranked = rank_candidates(cands)
    assert len(ranked) == 1


def test_rank_candidates_tie_breaking_by_asset_id():
    cands = [
        _make_cand("TSLA", "a2", 5.0),
        _make_cand("MSFT", "a1", 5.0),  # same rvol, a1 < a2 alphabetically → rank 1
    ]
    ranked = rank_candidates(cands)
    assert ranked[0]["symbol"] == "MSFT"
    assert ranked[1]["symbol"] == "TSLA"


def test_rank_candidates_adds_rvol_rank():
    cands = [_make_cand("AAPL", "a1", 3.0), _make_cand("TSLA", "a2", 5.0)]
    ranked = rank_candidates(cands)
    assert ranked[0]["rvol_rank"] == 1
    assert ranked[1]["rvol_rank"] == 2


def test_rank_candidates_fewer_than_20_returns_all():
    cands = [_make_cand(f"S{i}", f"a{i}", 2.0) for i in range(5)]
    ranked = rank_candidates(cands)
    assert len(ranked) == 5


def test_rank_candidates_empty_input():
    assert rank_candidates([]) == []


# ── entry_limit_price() ───────────────────────────────────────────────────────

def test_entry_limit_price_normal():
    # or_high=100, atr=10 → D=1.0 → limit = 100 + 0.25 = 100.25
    result = entry_limit_price(D("100"), D("10"))
    assert result == D("100.25")


def test_entry_limit_price_tiny_atr_returns_none():
    # atr=0.001 → D=0.0001 → 0.25*D=0.000025 → rounds to 100.00 → NOT > 100.00 → None
    result = entry_limit_price(D("100.00"), D("0.001"))
    assert result is None


def test_entry_limit_price_decimal_precision():
    result = entry_limit_price(D("50.00"), D("2.00"))
    # D = 0.10 * 2 = 0.20; limit = 50 + 0.25*0.20 = 50.05
    assert result == D("50.05")


def test_entry_limit_price_invalid_atr_raises():
    with pytest.raises(ValueError):
        entry_limit_price(D("100"), D("0"))

    with pytest.raises(ValueError):
        entry_limit_price(D("100"), D("-1"))


def test_entry_limit_price_invalid_or_high_raises():
    with pytest.raises(ValueError):
        entry_limit_price(D("0"), D("1"))


# ── stop_reference_price() ────────────────────────────────────────────────────

def test_stop_reference_price_normal():
    # entry=100, atr=10 → stop = 100 - 1.00 = 99.00
    result = stop_reference_price(D("100"), D("10"))
    assert result == D("99.00")


def test_stop_reference_price_tick_rounded_down():
    # entry=5.056, atr=0.50 → stop = 5.056 - 0.05 = 5.006 → rounds to 5.00
    result = stop_reference_price(D("5.056"), D("0.50"))
    assert result == D("5.00")


def test_stop_reference_price_raises_on_zero_atr():
    with pytest.raises(ValueError):
        stop_reference_price(D("100"), D("0"))


def test_stop_reference_price_raises_on_zero_entry():
    with pytest.raises(ValueError):
        stop_reference_price(D("0"), D("1"))


# ── is_entry_eligible() ───────────────────────────────────────────────────────

def test_is_entry_eligible_normal():
    # 13:00 ET = 18:00 UTC — well inside window
    now = datetime(2024, 1, 2, 18, 0, 0, tzinfo=UTC)
    eligible, reason = is_entry_eligible({"is_bullish": True}, now, _CLOSE_UTC, _FIN_UTC)
    assert eligible is True
    assert reason == "ELIGIBLE"


def test_is_entry_eligible_bearish_rejected():
    now = datetime(2024, 1, 2, 18, 0, 0, tzinfo=UTC)
    eligible, reason = is_entry_eligible({"is_bullish": False}, now, _CLOSE_UTC, _FIN_UTC)
    assert eligible is False
    assert reason == "BEARISH_OR_DOJI"


def test_is_entry_eligible_before_finalization():
    now = datetime(2024, 1, 2, 14, 35, 0, tzinfo=UTC)  # exactly at finalized_at
    eligible, reason = is_entry_eligible({"is_bullish": True}, now, _CLOSE_UTC, _FIN_UTC)
    assert eligible is False
    assert reason == "BEFORE_FINALIZATION"


def test_is_entry_eligible_after_cutoff():
    # 15:35 ET = 20:35 UTC; cutoff = 15:30 ET = 20:30 UTC
    now = datetime(2024, 1, 2, 20, 35, 0, tzinfo=UTC)
    eligible, reason = is_entry_eligible({"is_bullish": True}, now, _CLOSE_UTC, _FIN_UTC)
    assert eligible is False
    assert reason == "ENTRY_WINDOW_CLOSED"


def test_is_entry_eligible_exactly_at_cutoff():
    # Cutoff = close - 30min; at exactly cutoff → rejected (>= check)
    cutoff = _CLOSE_UTC - timedelta(minutes=30)
    eligible, reason = is_entry_eligible({"is_bullish": True}, cutoff, _CLOSE_UTC, _FIN_UTC)
    assert eligible is False
    assert reason == "ENTRY_WINDOW_CLOSED"


def test_eod_liquidation_time():
    close = datetime(2024, 1, 2, 21, 0, 0, tzinfo=UTC)
    expected = datetime(2024, 1, 2, 20, 45, 0, tzinfo=UTC)
    assert eod_liquidation_time(close) == expected


def test_entry_cutoff_time():
    close = datetime(2024, 1, 2, 21, 0, 0, tzinfo=UTC)
    expected = datetime(2024, 1, 2, 20, 30, 0, tzinfo=UTC)
    assert entry_cutoff_time(close) == expected


# ── is_breakout() ─────────────────────────────────────────────────────────────

def test_is_breakout_crosses_above():
    assert is_breakout(D("10.01"), D("10.00"), D("9.99")) is True


def test_is_breakout_already_above_no_retrigger():
    # Both prev and current above OR high → not a fresh crossing
    assert is_breakout(D("10.05"), D("10.00"), D("10.01")) is False


def test_is_breakout_at_or_high_not_breakout():
    assert is_breakout(D("10.00"), D("10.00"), D("9.90")) is False


def test_is_breakout_first_observation_above():
    # None prev_price → first observation above is a crossing
    assert is_breakout(D("10.01"), D("10.00"), None) is True


def test_is_breakout_at_level_then_above():
    # prev was exactly at or_high → still a crossing when current > or_high
    assert is_breakout(D("10.01"), D("10.00"), D("10.00")) is True


def test_is_breakout_below_no_trigger():
    assert is_breakout(D("9.99"), D("10.00"), D("9.98")) is False


def test_is_breakout_rearms_after_drop():
    # Went above, dropped back to level, then goes above again
    or_high = D("10.00")
    # First crossing
    assert is_breakout(D("10.01"), or_high, D("9.99")) is True
    # Drops back
    assert is_breakout(D("9.99"), or_high, D("10.01")) is False
    # Re-arms: prev is now 9.99 (below), crosses again
    assert is_breakout(D("10.01"), or_high, D("9.99")) is True


# ── signal_id() ───────────────────────────────────────────────────────────────

def test_signal_id_deterministic():
    s = date(2024, 1, 2)
    t = datetime(2024, 1, 2, 14, 36, 0, tzinfo=UTC)
    id1 = signal_id(s, "AAPL", t, D("150.25"), FEED_IEX)
    id2 = signal_id(s, "AAPL", t, D("150.25"), FEED_IEX)
    assert id1 == id2


def test_signal_id_different_symbol():
    s = date(2024, 1, 2)
    t = datetime(2024, 1, 2, 14, 36, 0, tzinfo=UTC)
    id1 = signal_id(s, "AAPL", t, D("150.25"), FEED_IEX)
    id2 = signal_id(s, "TSLA", t, D("150.25"), FEED_IEX)
    assert id1 != id2


def test_signal_id_different_session():
    t = datetime(2024, 1, 2, 14, 36, 0, tzinfo=UTC)
    id1 = signal_id(date(2024, 1, 2), "AAPL", t, D("150.25"), FEED_IEX)
    id2 = signal_id(date(2024, 1, 3), "AAPL", t, D("150.25"), FEED_IEX)
    assert id1 != id2


def test_signal_id_is_valid_sha256():
    s = date(2024, 1, 2)
    t = datetime(2024, 1, 2, 14, 36, 0, tzinfo=UTC)
    sid = signal_id(s, "AAPL", t, D("150.25"), FEED_IEX)
    assert len(sid) == 64
    int(sid, 16)  # valid hex
