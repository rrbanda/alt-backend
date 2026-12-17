"""Parity: the backtest's production entry decisions equal the live code's decisions.

Where live is pure the backtest calls it directly (single source of truth); where live is
async / I/O-bound the backtest re-states the rule and these tests drive the live
coroutine with the same inputs and assert identical outcomes.
"""

from __future__ import annotations

import asyncio
import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from backtest.config import production
from backtest.live_entry import (
    bar_crossing,
    is_retest,
    relative_weakness,
    worst_entry_and_limit,
)


def _d(x: float, q: str = "0.01") -> Decimal:
    return Decimal(str(x)).quantize(Decimal(q))


# ---------------------------------------------------------------------------
# Crossing detector vs the live ORBStream
# ---------------------------------------------------------------------------


def _live_crossing_minutes(
    or_high: Decimal, p0: Decimal, ticks: list[tuple[datetime, Decimal]]
) -> set[datetime]:
    from app.brokers.orb_stream import ORBStream, OROpeningRange  # noqa: PLC0415

    fired: list[datetime] = []

    async def on_breakout(ev):  # type: ignore[no-untyped-def]
        fired.append(ev.trigger_time)

    async def run() -> None:
        s = ORBStream(["XYZ"], "k", "s", on_breakout)
        t_pre = ticks[0][0].replace(minute=35, second=10)  # 09:35:10 ET: sets prev, not armed
        await s._handle_trade({"S": "XYZ", "p": str(p0), "s": 1, "t": t_pre.isoformat()})
        s.finalize_opening_range("XYZ", OROpeningRange(
            symbol="XYZ", or_open=or_high - 1, or_high=or_high, or_low=or_high - 2,
            or_close=or_high - Decimal("0.5"), or_volume=1, observed_at=t_pre,
            is_bullish=True, trade_count=1,
        ))
        for ts, p in ticks:
            await s._handle_trade({"S": "XYZ", "p": str(p), "s": 1, "t": ts.isoformat()})

    asyncio.run(run())
    return {t.replace(second=0, microsecond=0) for t in fired}


def test_bar_crossing_matches_live_stream_on_random_tick_paths() -> None:
    """Aggregate random tick paths into 1-minute bars: on every bar the model calls
    unambiguous, 'crossed' equals 'the live stream fired a breakout in that minute'."""
    rng = random.Random(7)
    or_high = Decimal("50.00")
    checked = ambiguous = fired_bars = 0
    for _ in range(60):
        p = 50.0 + rng.uniform(-0.3, 0.3)
        p0 = _d(p)
        start = datetime(2024, 3, 5, 14, 36, tzinfo=UTC)  # 09:36 ET
        ticks: list[tuple[datetime, Decimal]] = []
        for i in range(30 * 12):  # 30 minutes, a tick every 5 s
            p += rng.gauss(0, 0.04)
            ticks.append((start + timedelta(seconds=5 * i), _d(p)))
        live = _live_crossing_minutes(or_high, p0, ticks)

        bars: dict[datetime, list[Decimal]] = {}
        for ts, px in ticks:
            bars.setdefault(ts.replace(second=0), []).append(px)
        armed = p0 <= or_high
        for minute in sorted(bars):
            pxs = bars[minute]
            crossed, amb = bar_crossing(armed, max(pxs), min(pxs), pxs[-1], or_high)
            if amb:
                ambiguous += 1
            else:
                checked += 1
                assert crossed == (minute in live), (minute, pxs, armed)
                fired_bars += crossed
            armed = pxs[-1] <= or_high
    assert checked > 500 and fired_bars > 20
    assert ambiguous < checked


# ---------------------------------------------------------------------------
# Relative strength vs app.orb_entry._check_relative_strength
# ---------------------------------------------------------------------------


def test_relative_weakness_matches_live_coroutine() -> None:
    from app import orb_entry  # noqa: PLC0415

    rng = random.Random(11)
    tol = production().params.rs_tolerance
    cases = 0
    for i in range(400):
        spy_prior = _d(rng.uniform(300, 450))
        spy_last = None if i % 37 == 0 else _d(float(spy_prior) * (1 + rng.uniform(-0.03, 0.03)))
        prior = None if i % 41 == 0 else _d(rng.uniform(5, 300))
        base = float(prior) if prior is not None else 50.0
        latest = _d(base * (1 + rng.uniform(-0.04, 0.06)))
        with patch.object(orb_entry, "_latest_trade_price", AsyncMock(return_value=spy_last)):
            live = asyncio.run(orb_entry._check_relative_strength(
                "XYZ", {"prior_close": prior}, latest, spy_prior, "sip", executor=None,  # type: ignore[arg-type]
            ))
        assert relative_weakness(latest, prior, spy_last, spy_prior, tol) == live
        cases += live
    assert cases > 20  # both outcomes exercised


def test_relative_weakness_skipped_without_spy_prior_close() -> None:
    # live: `if spy_prior is not None and spy_prior > 0` guards the whole check
    assert relative_weakness(Decimal("1"), Decimal("100"), Decimal("500"), None,
                             Decimal("0.005")) is False


# ---------------------------------------------------------------------------
# Quote classification / pricing vs app.orb_signal
# ---------------------------------------------------------------------------


def test_retest_classification_matches_live_quote() -> None:
    from app import orb_signal  # noqa: PLC0415

    limit = Decimal("50.05")
    for last in (Decimal("49.90"), Decimal("50.05"), Decimal("50.06"), Decimal("53.00")):
        for etf in (False, True):
            with patch.object(orb_signal, "_latest_trade_price", AsyncMock(return_value=last)):
                live = asyncio.run(orb_signal._fetch_and_classify_quote(
                    "XYZ", limit, etf, "sip", executor=None,  # type: ignore[arg-type]
                ))
            assert live is not None
            live_retest, live_type, _ = live
            _, _, retest, order_type = worst_entry_and_limit(limit, Decimal("50.00"), etf, last)
            assert (retest, order_type) == (live_retest, live_type)
            assert is_retest(last, limit) == live_retest


def test_worst_entry_and_submitted_limit_match_live() -> None:
    from app.orb_signal import _calculate_entry_limit, _worst_entry_price  # noqa: PLC0415

    rng = random.Random(3)
    for _ in range(300):
        or_high = _d(rng.uniform(5, 400))
        lim = or_high + _d(rng.uniform(0.01, 0.5))
        last = _d(float(or_high) * (1 + rng.uniform(-0.01, 0.05)))
        etf = rng.random() < 0.3
        worst, submitted, retest, _ = worst_entry_and_limit(lim, or_high, etf, last)
        live_sub = _calculate_entry_limit(lim, or_high, etf, last > lim, last)
        assert submitted == live_sub
        assert worst == max(live_sub, _worst_entry_price(lim, or_high, etf, last))
        if not etf:
            assert worst == lim  # stocks are sized at entry_limit, never at the last print


# ---------------------------------------------------------------------------
# Production preset reads every entry rule from the live sources
# ---------------------------------------------------------------------------


def test_production_preset_entry_rules_come_from_live() -> None:
    from app import orb_entry  # noqa: PLC0415
    from app.research.alt_orb import RULE_MANIFEST  # noqa: PLC0415

    p = production().params
    assert p.entry_mode == "production_confirm_limit"
    assert p.confirm_seconds == RULE_MANIFEST["candle_confirm_seconds"][0]
    assert p.entry_ttl_seconds == RULE_MANIFEST["entry_ttl_seconds"][0]
    assert p.retest_ttl_seconds == RULE_MANIFEST["entry_retest_ttl_seconds"][0]
    assert p.entry_cutoff_min_before_close == RULE_MANIFEST["entry_cutoff_min_before_close"][0]
    assert p.eod_exit_min_before_close == RULE_MANIFEST["eod_liquidation_min_before_close"][0]
    assert p.breakeven_at_r is None and RULE_MANIFEST["breakeven_at_r"][0] is None
    assert p.dead_zone is None
    assert p.profit_target_r is None and RULE_MANIFEST["exit_rule"][0] == "stop_or_eod"
    assert p.min_quantity == orb_entry._MIN_QUANTITY
    assert p.rs_filter and p.range_filter and p.macro_blackout
    assert p.bear_regime_reduction and p.vix_stress_reduction
    assert p.max_open_positions == 20
