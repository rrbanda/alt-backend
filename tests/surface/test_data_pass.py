"""Data pass: SIP split-adjusted daily bars, like-for-like RVOL, full-market liquidity cap,
last-trade confirmation, request budgeting, stream slot reservation, and 5-minute OR bars.

Unit tests only — no real DB or Alpaca API.
"""
from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.execution.intents import AccountState, ORBSessionState

ET = ZoneInfo("America/New_York")


def _bars(n: int, h="10.5", low="9.5", c="10", v=1_000_000) -> list[dict]:
    return [{"h": h, "l": low, "c": c, "v": v} for _ in range(n)]


def _session() -> ORBSessionState:
    return ORBSessionState(session_id="sess-test", session_date=date(2026, 12, 7))


def _http_error(status: int) -> httpx.HTTPStatusError:
    req = httpx.Request("GET", "https://data.alpaca.markets/v2/stocks/bars")
    return httpx.HTTPStatusError("err", request=req, response=httpx.Response(status))


# ── Daily bars: SIP, split-adjusted, prior session only ───────────────────────


def test_daily_bars_end_excludes_today():
    from app.orb_universe import _daily_bars_end

    end = datetime.fromisoformat(_daily_bars_end(date(2026, 12, 7))).astimezone(ET)
    assert (end.date(), end.time()) == (date(2026, 12, 6), time(23, 59))


@pytest.mark.asyncio
async def test_fetch_daily_bars_uses_sip_split_adjusted_in_batches_of_100():
    from app.orb_universe import fetch_daily_bars

    ex = AsyncMock()
    ex.get_bars = AsyncMock(side_effect=lambda syms, *a, **k: {s: [] for s in syms})
    syms = [f"S{i}" for i in range(250)]
    await fetch_daily_bars(ex, syms, date(2026, 12, 7), 45)
    assert ex.get_bars.await_count == 3
    for c in ex.get_bars.await_args_list:
        assert c.kwargs["feed"] == "sip"
        assert c.kwargs["adjustment"] == "split"
        assert c.kwargs["limit"] == 10000
        assert len(c.args[0]) <= 100


@pytest.mark.asyncio
async def test_fetch_daily_bars_falls_back_to_iex_when_sip_refused():
    from app.orb_universe import fetch_daily_bars

    async def get_bars(syms, *a, **k):
        if k["feed"] == "sip":
            raise _http_error(403)
        return {s: _bars(20) for s in syms}

    ex = AsyncMock()
    ex.get_bars = AsyncMock(side_effect=get_bars)
    out = await fetch_daily_bars(ex, ["AAPL"], date(2026, 12, 7), 45)
    assert len(out["AAPL"]) == 20
    assert ex.get_bars.await_args_list[-1].kwargs["feed"] == "iex"


def test_daily_bar_stats():
    from app.orb_universe import daily_bar_stats

    assert daily_bar_stats(_bars(14)) is None
    bars = _bars(19) + [{"h": "11", "l": "10", "c": "11", "v": 2_000_000}]
    s = daily_bar_stats(bars)
    assert s is not None
    assert s["prior_close"] == Decimal("11")
    assert s["adv_shares"] == Decimal(19 * 1_000_000 + 2_000_000) / 20
    assert s["gap_pct"] == Decimal("0.1")


@pytest.mark.asyncio
async def test_attach_iex_volume_share_and_clamp():
    from app.orb_universe import attach_iex_volume_share

    universe = [
        {"symbol": "AAPL", "adv_shares": Decimal("50000000")},   # IEX 1.5M → 3%
        {"symbol": "TINY", "adv_shares": Decimal("10000000")},   # IEX 1k → clamped to 1%
        {"symbol": "NONE", "adv_shares": Decimal("1000000")},    # no IEX bars
    ]
    ex = AsyncMock()
    ex.get_bars = AsyncMock(return_value={
        "AAPL": _bars(20, v=1_500_000), "TINY": _bars(20, v=1_000), "NONE": [],
    })
    await attach_iex_volume_share(universe, date(2026, 12, 7), ex)
    assert ex.get_bars.await_args.kwargs["feed"] == "iex"
    assert universe[0]["iex_volume_share"] == Decimal("0.03")
    assert universe[1]["iex_volume_share"] == Decimal("0.01")
    # no IEX bars → the universe median share, not raw IEX volume (30-50x too strict)
    assert universe[2]["iex_volume_share"] == Decimal("0.03")


@pytest.mark.asyncio
async def test_attach_iex_volume_share_no_data_anywhere_leaves_unset():
    from app.orb_universe import attach_iex_volume_share

    universe = [{"symbol": "NONE", "adv_shares": Decimal("1000000")}]
    ex = AsyncMock()
    ex.get_bars = AsyncMock(return_value={"NONE": []})
    await attach_iex_volume_share(universe, date(2026, 12, 7), ex)
    assert "iex_volume_share" not in universe[0]


# ── RVOL like-for-like and liquidity volume ───────────────────────────────────


def _snap(vol: int) -> dict:
    return {"or_high": Decimal("101"), "or_low": Decimal("100"), "or_open": Decimal("100.2"),
            "or_close": Decimal("100.9"), "or_volume": vol, "is_bullish": True}


def _u(**kw) -> dict:
    base = {"asset_id": "a", "atr14": Decimal("3"), "adv20": Decimal("1"),
            "adv_shares": Decimal("1"), "prior_close": Decimal("100")}
    base.update(kw)
    return base


def test_tv_rvol_no_longer_rescues_low_iex_rvol():
    from app.orb_or_collection import _compute_ranked_candidates

    out = _compute_ranked_candidates(
        {"X": _snap(50_000)}, {"X": _u(tv_rvol=Decimal("9"))}, {"X": [100_000] * 14}
    )
    assert out == []


def test_no_iex_baseline_excluded_even_with_tv_rvol():
    from app.orb_or_collection import _compute_ranked_candidates

    out = _compute_ranked_candidates({"X": _snap(500_000)}, {"X": _u(tv_rvol=Decimal("9"))}, {})
    assert out == []


def test_rvol_is_iex_only_and_liquidity_scaled():
    from app.orb_or_collection import _compute_ranked_candidates

    out = _compute_ranked_candidates(
        {"X": _snap(300_000)},
        {"X": _u(tv_rvol=Decimal("9"), iex_volume_share=Decimal("0.03"))},
        {"X": [100_000] * 14},
    )
    assert out[0]["rvol"] == Decimal("3")
    assert out[0]["liquidity_volume"] == 10_000_000


def test_liquidity_volume_without_share_stays_raw():
    from app.orb_or_collection import _compute_ranked_candidates

    out = _compute_ranked_candidates({"X": _snap(300_000)}, {"X": _u()}, {"X": [100_000] * 14})
    assert out[0]["liquidity_volume"] == 300_000


def test_candidate_carries_sector_for_rotation_gate():
    from app.orb_or_collection import _compute_ranked_candidates

    out = _compute_ranked_candidates(
        {"X": _snap(300_000), "Y": _snap(300_000)},
        {"X": _u(sector="Technology"), "Y": _u()},
        {"X": [100_000] * 14, "Y": [100_000] * 14},
    )
    by_sym = {c["symbol"]: c for c in out}
    assert by_sym["X"]["sector"] == "Technology"
    assert by_sym["Y"]["sector"] == ""


def test_etf_floor_exempt_from_rvol_threshold_and_ranks_last():
    from app.orb_or_collection import _compute_ranked_candidates

    out = _compute_ranked_candidates(
        {"SPY": _snap(50_000), "X": _snap(300_000)},
        {"SPY": _u(is_etf_floor=True), "X": _u()},
        {"SPY": [100_000] * 14, "X": [100_000] * 14},
    )
    assert [c["symbol"] for c in out] == ["X", "SPY"]


@pytest.mark.asyncio
async def test_allocation_uses_liquidity_volume():
    from app import orb_entry

    db = MagicMock()
    res = MagicMock()
    res.mappings.return_value.all.return_value = []
    db.execute = AsyncMock(return_value=res)
    db.scalar = AsyncMock(return_value=0)
    alloc = MagicMock(quantity=0, binding_constraint="q_liquidity")
    acct = AccountState(id="a", account_number="n", equity=Decimal("100000"),
                        cash=Decimal("100000"))
    with patch.object(orb_entry, "_query_live_exposure", AsyncMock(return_value=(0, 0, 0))), \
         patch.object(orb_entry.orb_portfolio, "allocate", return_value=alloc) as allocate, \
         patch.object(orb_entry, "_persist_signal_rejection", AsyncMock()):
        await orb_entry._compute_entry_allocation(
            db, "sess-test", "X", Decimal("101"), Decimal("100"),
            {"or_volume": 300_000, "liquidity_volume": 10_000_000},
            acct, Decimal("101"), datetime.now(UTC), _session(),
        )
    assert allocate.call_args.kwargs["or_volume"] == 10_000_000


# ── Last-trade confirmation ───────────────────────────────────────────────────


def _trade(price="101.5", age=2.0, nanos=True) -> dict:
    ts = datetime.now(UTC) - timedelta(seconds=age)
    t = ts.strftime("%Y-%m-%dT%H:%M:%S.%f") + ("123Z" if nanos else "Z")
    return {"p": price, "s": 100, "t": t}


@pytest.mark.asyncio
async def test_latest_trade_price_fresh():
    # _trade() must be called at test execution time, not at parametrize collection time,
    # because _latest_trade_price rejects trades older than 60 s and CI can take minutes
    # between collection and execution.
    from app.orb_signal import _latest_trade_price

    ex = AsyncMock()
    ex.get_latest_trade = AsyncMock(return_value=_trade())
    assert await _latest_trade_price("X", "iex", ex) == Decimal("101.5")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("trade", "expected"),
    [
        (_trade(age=120), None),     # always stale (120 s > 60 s threshold, can only grow)
        (_trade(price="0"), None),   # zero price — rejected before age check
        ({"p": "101.5"}, None),      # missing "t" key — no timestamp
        ({}, None),                  # empty dict
    ],
)
async def test_latest_trade_price_rejects(trade, expected):
    from app.orb_signal import _latest_trade_price

    ex = AsyncMock()
    ex.get_latest_trade = AsyncMock(return_value=trade)
    assert await _latest_trade_price("X", "iex", ex) == expected


@pytest.mark.asyncio
async def test_latest_trade_price_fetch_error_is_none():
    from app.orb_signal import _latest_trade_price

    ex = AsyncMock()
    ex.get_latest_trade = AsyncMock(side_effect=RuntimeError("down"))
    assert await _latest_trade_price("X", "iex", ex) is None


@pytest.mark.asyncio
async def test_classify_rejects_when_trade_unavailable_and_detects_retest():
    from app.orb_signal import _fetch_and_classify_quote

    ex = AsyncMock()
    ex.get_latest_trade = AsyncMock(side_effect=RuntimeError("down"))
    assert await _fetch_and_classify_quote("X", Decimal("101"), False, "iex", ex) is None

    ex.get_latest_trade = AsyncMock(return_value=_trade("101.6"))
    assert await _fetch_and_classify_quote("X", Decimal("101.2"), False, "iex", ex) == (
        True, "limit", Decimal("101.6"),
    )
    ex.get_latest_quote.assert_not_awaited()


async def _confirm(last_price, sess=None):
    from app import orb_entry

    sess = sess or _session()
    cand = {"symbol": "X", "or_high": Decimal("101"), "entry_limit": Decimal("101.2")}
    ex = AsyncMock()
    with patch.object(orb_entry.asyncio, "sleep", AsyncMock()), \
         patch.object(orb_entry, "_latest_trade_price", AsyncMock(return_value=last_price)), \
         patch.object(orb_entry, "_persist_signal_rejection", AsyncMock()) as rej, \
         patch.object(orb_entry, "process_breakout_signal", AsyncMock()) as pbs:
        await orb_entry._confirm_and_enter(
            "X", "sess-test", cand, Decimal("101.1"), datetime.now(UTC), ex,
            datetime.now(UTC), datetime.now(UTC), session=sess,
        )
    return rej, pbs, sess


@pytest.mark.asyncio
async def test_confirmation_rejects_without_fresh_trade():
    rej, pbs, _ = await _confirm(None)
    assert rej.call_args[0][-1] == "LAST_TRADE_UNAVAILABLE"
    pbs.assert_not_awaited()


@pytest.mark.asyncio
async def test_confirmation_rejects_when_last_trade_back_inside_range():
    rej, pbs, _ = await _confirm(Decimal("100.9"))
    assert rej.call_args[0][-1] == "CANDLE_CLOSE_REJECTED"
    pbs.assert_not_awaited()


@pytest.mark.asyncio
async def test_confirmation_passes_session_through():
    rej, pbs, sess = await _confirm(Decimal("101.1"))
    rej.assert_not_awaited()
    assert pbs.call_args.kwargs["session"] is sess
    assert pbs.call_args.kwargs["trigger_price"] == Decimal("101.1")


# ── Request budget ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_scan_fetches_daily_bars_for_survivors_only():
    from app.orb_scan import build_universe_from_premarket_scan

    scan = [
        {"symbol": "GOOD", "close": 50, "atr": 2, "avg_volume_10d": 5_000_000,
         "gap_pct": 5, "relative_volume": 3},
        {"symbol": "CHEAP", "close": 2, "atr": 1, "avg_volume_10d": 5_000_000},
    ] + [{"symbol": f"BAD{i}", "close": 50, "atr": 0.01, "avg_volume_10d": 10}
         for i in range(150)]
    ex = AsyncMock()
    ex.get_bars = AsyncMock(return_value={"GOOD": _bars(20, c="50")})
    universe = await build_universe_from_premarket_scan(scan, date(2026, 12, 7), ex)
    ex.get_bars.assert_awaited_once()
    assert ex.get_bars.await_args.args[0] == ["GOOD"]
    assert universe[0]["prior_close"] == Decimal("50")


@pytest.mark.asyncio
async def test_get_bars_sends_adjustment_and_bounds_429_retries():
    from app.execution import alpaca
    from app.execution.alpaca import AlpacaExecutor

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(429)

    ex = AlpacaExecutor()
    ex._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with patch.object(alpaca.asyncio, "sleep", AsyncMock()), \
         pytest.raises(httpx.HTTPStatusError):
        await ex.get_bars(["AAPL"], "a", "b", feed="sip", adjustment="split")
    assert len(seen) == 1 + alpaca._MAX_429_RETRIES
    assert seen[0].url.params["adjustment"] == "split"


@pytest.mark.asyncio
async def test_rate_limiter_waits_when_window_full():
    from app.execution import alpaca

    limiter = alpaca._RateLimiter(2)
    waits: list[float] = []

    async def fake_sleep(s):
        waits.append(s)
        limiter._sent.clear()  # the window has rolled over

    with patch.object(alpaca.asyncio, "sleep", fake_sleep):
        for _ in range(3):
            await limiter.acquire()
    assert len(waits) == 1 and 0 < waits[0] <= 60.01


# ── Stream slots ──────────────────────────────────────────────────────────────


def test_fit_stream_cap_reserves_etf_slots():
    from app.orb_session import _fit_stream_cap

    universe = [{"symbol": f"S{i}"} for i in range(30)] + [
        {"symbol": "QQQ", "is_etf_floor": True}, {"symbol": "SPY", "is_etf_floor": True},
    ]
    kept = _fit_stream_cap(universe)
    syms = [u["symbol"] for u in kept]
    assert len(syms) == 30
    assert syms[:2] == ["QQQ", "SPY"]
    assert syms[2:] == [f"S{i}" for i in range(28)]


def test_stock_slots_leave_room_for_etf_floor():
    from app.orb_universe import ETF_FLOOR_SYMBOLS, STOCK_SLOTS, STREAM_SYMBOL_CAP

    assert STOCK_SLOTS + len(ETF_FLOOR_SYMBOLS) == STREAM_SYMBOL_CAP


# ── Opening-range bars end before 09:35 ───────────────────────────────────────


def _minute_bars(day: date, minutes: range) -> list[dict]:
    return [{"t": f"{day.isoformat()}T09:{m:02d}:00-05:00", "o": "100", "h": f"{100 + m - 29}",
             "l": "99", "c": "100.5", "v": 1000} for m in minutes]


def test_or_window_bars_drops_0935_and_other_days():
    from app.brokers.orb_stream import or_window_bars

    day = date(2026, 12, 7)
    bars = _minute_bars(day, range(30, 36)) + _minute_bars(date(2026, 12, 4), range(30, 32))
    kept = or_window_bars(bars, day)
    assert [b["t"][11:16] for b in kept] == ["09:30", "09:31", "09:32", "09:33", "09:34"]


@pytest.mark.asyncio
async def test_rest_batch_builds_five_minute_range():
    from app.orb_or_collection import _collect_or_rest_batch

    day = date(2026, 12, 7)
    ex = AsyncMock()
    ex.get_bars = AsyncMock(return_value={"X": _minute_bars(day, range(30, 36))})
    sess = _session()
    with patch("app.orb_or_collection.asyncio.sleep", AsyncMock()):
        await _collect_or_rest_batch(day, [{"symbol": "X"}], ex, session=sess)
    assert sess.or_data["X"]["or_volume"] == 5000
    assert sess.or_data["X"]["or_high"] == Decimal("105")  # 09:35 bar (high 106) excluded


@pytest.mark.asyncio
async def test_fetch_rest_opening_range_filters_0935():
    from app.brokers import orb_stream

    day = date(2026, 12, 7)
    body = {"bars": {"X": _minute_bars(day, range(30, 36))}}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    real_client = httpx.AsyncClient

    def client_factory(*a, **k):
        return real_client(transport=httpx.MockTransport(handler))

    with patch.object(orb_stream.httpx, "AsyncClient", client_factory):
        snap = await orb_stream.fetch_rest_opening_range("X", day, "k", "s")
    assert snap is not None
    assert snap.or_volume == 5000
    assert snap.trade_count == 5


@pytest.mark.asyncio
async def test_finalize_reuses_rest_batch_instead_of_refetching():
    from app.orb_or_collection import _finalize_or_from_stream

    sess = _session()
    sess.or_data["X"] = {"or_open": Decimal("100"), "or_high": Decimal("101"),
                         "or_low": Decimal("99"), "or_close": Decimal("100.5"),
                         "or_volume": 5000, "is_bullish": True}
    stream = MagicMock()
    stream._accum = {}
    stream.get_opening_range = MagicMock(return_value=None)
    with patch("app.brokers.orb_stream.fetch_rest_opening_range", AsyncMock()) as rest:
        await _finalize_or_from_stream(stream, ["X"], date(2026, 12, 7), session=sess)
    rest.assert_not_awaited()
    assert stream.finalize_opening_range.call_args.args[1].or_high == Decimal("101")
