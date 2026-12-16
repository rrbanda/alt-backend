"""Full-universe RVOL selection (ALTOGUARDA_ORB_FULL_UNIVERSE_RVOL) with simulated bars."""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app import orb_full_universe as fu_mod
from app.brokers.orb_stream import ORBStream
from app.config import settings
from app.execution.intents import ORBSessionState
from app.orb_full_universe import (
    FullUniverse,
    expected_baseline_requests,
    expected_or_requests,
    fetch_or_bars_batched,
    looks_like_etp,
    prepare_full_universe,
    rank_by_rvol,
    select_full_universe,
)
from app.orb_utilities import ET
from app.research import alt_orb

_REAL_LOAD_SECTOR_MAP = fu_mod.load_sector_map  # captured before the autouse stub


@pytest.fixture(autouse=True)
def _no_sector_map(monkeypatch):
    """Synthetic symbols are not in the checked-in sector map; tests that exercise the
    map install their own via monkeypatch."""
    monkeypatch.setattr(fu_mod, "load_sector_map", lambda *a, **k: {})

D = date(2026, 12, 16)  # Wednesday


def _ts(day: date, hh: int, mm: int) -> str:
    return datetime.combine(day, time(hh, mm), tzinfo=ET).isoformat()


def _or_bars(day: date, vol_per_min: int, o="10.00", h="10.50", low="9.90", c="10.40"):
    return [
        {"t": _ts(day, 9, 30 + i), "o": o, "h": h, "l": low, "c": c, "v": vol_per_min}
        for i in range(6)  # includes the 09:35 bar (inclusive end) which must be dropped
    ]


class FakeExecutor:
    """Serves 1Min OR bars from `or_vols` (symbol → per-minute volume) and records calls."""

    def __init__(self, or_vols: dict[str, int], latency: float = 0.0, fail_first: int = 0,
                 daily: dict[str, list[dict[str, Any]]] | None = None,
                 assets: list[dict[str, Any]] | None = None,
                 history_vol: dict[str, int] | None = None) -> None:
        self.or_vols = or_vols
        self.latency = latency
        self.fail_first = fail_first
        self.daily = daily or {}
        self.assets = assets or []
        self.history_vol = history_vol or {}
        self.calls: list[tuple[str, int]] = []
        self.in_flight = 0
        self.max_in_flight = 0

    async def get_assets(self, **_: Any) -> list[dict[str, Any]]:
        return self.assets

    async def get_bars(self, symbols, start, end, timeframe="1Day", feed="iex", limit=50,
                       adjustment=None):
        self.calls.append((timeframe, len(symbols)))
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.latency:
                await asyncio.sleep(self.latency)
            if self.fail_first > 0:
                self.fail_first -= 1
                raise RuntimeError("simulated 500")
            if timeframe == "1Day":
                return {s: self.daily.get(s, []) for s in symbols}
            day = datetime.fromisoformat(start).date()
            if day == D:
                return {s: _or_bars(D, self.or_vols[s]) for s in symbols if s in self.or_vols}
            return {s: _or_bars(day, self.history_vol[s])[:5] for s in symbols
                    if s in self.history_vol}
        finally:
            self.in_flight -= 1


def _item(sym: str) -> dict[str, Any]:
    return {"symbol": sym, "asset_id": f"id-{sym}", "atr14": Decimal("1.00"),
            "adv20": Decimal("1e8"), "adv_shares": Decimal("5e6"),
            "prior_close": Decimal("10"), "gap_pct": Decimal("0")}


def _fu(n: int, base_vol: int = 1000) -> FullUniverse:
    syms = [f"S{i:03d}" for i in range(n)]
    return FullUniverse(D, {s: _item(s) for s in syms}, {s: [base_vol] * 14 for s in syms})


ETF_ITEMS = [
    {**_item("SPY"), "asset_id": "SPY", "is_etf_floor": True, "from_scan": False},
    {**_item("QQQ"), "asset_id": "QQQ", "is_etf_floor": True, "from_scan": False},
]


# ── pure helpers ────────────────────────────────────────────────────────────


def test_request_math_for_1500_and_3000_symbols():
    assert expected_or_requests(1500) == 15
    assert expected_or_requests(3000) == 30
    assert expected_or_requests(2501) == 26
    # cold baseline cache: ~16 weekdays walked back × 30 chunks
    assert expected_baseline_requests(3000, 16) == 480
    # warm cache: only yesterday is missing
    assert expected_baseline_requests(3000, 1) == 30


def test_etp_name_heuristic():
    assert looks_like_etp("SPDR S&P 500 ETF Trust")
    assert looks_like_etp("ProShares UltraPro QQQ")
    assert looks_like_etp("Direxion Daily Semiconductor Bull 3X Shares")
    assert looks_like_etp("iPath Series B S&P 500 VIX Short-Term Futures ETN")
    assert not looks_like_etp("NVIDIA Corporation Common Stock")
    assert not looks_like_etp("Realty Income Corporation")
    assert not looks_like_etp("Federal Realty Investment Trust")  # REIT = common stock
    assert not looks_like_etp(None)


def test_rank_by_rvol_threshold_order_and_exclusions():
    snaps = {s: {"or_volume": v} for s, v in
             {"A": 3000, "B": 1500, "C": 999, "D": 1500, "SPY": 9000, "E": 5000}.items()}
    base = {s: [1000] * 14 for s in ("A", "B", "C", "D", "SPY")}  # E has no baseline
    ranked = rank_by_rvol(snaps, base, exclude={"SPY"})
    assert [s for s, _ in ranked] == ["A", "B", "D"]  # C below 1.0; tie broken by symbol
    assert ranked[0][1] == Decimal("3")


# ── 09:35 batched fetch ─────────────────────────────────────────────────────


async def test_batched_fetch_2500_symbols_request_count_and_concurrency():
    syms = [f"S{i:04d}" for i in range(2500)]
    ex = FakeExecutor({s: 100 for s in syms}, latency=0.02)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    snaps, stats = await fetch_or_bars_batched(syms, D, ex, per_request=100, concurrency=5)
    elapsed = loop.time() - t0
    assert stats == {"requests": 25, "failed_requests": 0}
    assert len(ex.calls) == 25 and ex.max_in_flight == 5
    assert len(snaps) == 2500
    assert elapsed < 25 * 0.02  # parallel, not sequential
    s = snaps["S0000"]
    assert s["or_volume"] == 500  # 5 bars × 100; the 09:35 bar is excluded
    assert s["or_high"] == Decimal("10.50") and s["is_bullish"] is True


async def test_batched_fetch_partial_failure_keeps_other_chunks():
    syms = [f"S{i:03d}" for i in range(300)]
    ex = FakeExecutor({s: 100 for s in syms}, fail_first=1)
    snaps, stats = await fetch_or_bars_batched(syms, D, ex, per_request=100, concurrency=1)
    assert stats["failed_requests"] == 1
    assert len(snaps) == 200


# ── selection ───────────────────────────────────────────────────────────────


async def test_select_top20_by_rvol_plus_etf_floor_and_scan_features():
    fu = _fu(60)
    or_vols = {f"S{i:03d}": (i + 1) * 20 for i in range(60)}  # OR vol (5 bars) = (i+1)*100
    or_vols.update({"SPY": 50, "QQQ": 50})
    ex = FakeExecutor(or_vols)
    fallback = [{**_item("S010"), "sector": "Technology", "from_scan": True, "tv_rvol": "3.1"},
                *ETF_ITEMS]
    with patch.object(settings, "ALTOGUARDA_ORB_FULL_UNIVERSE_MIN_COVERAGE", 0.5):
        sel = await select_full_universe(fu, fallback, {"SPY": [1] * 14}, D, ex)
    assert sel is not None
    # RVOL = (i+1)*100/1000 ≥ 1 ⇔ i ≥ 9 → 51 qualify; top 20 = S059..S040
    assert len(sel.ranked) == 51
    stocks = [u["symbol"] for u in sel.universe if not u.get("is_etf_floor")]
    assert stocks == [f"S{i:03d}" for i in range(59, 39, -1)]
    assert [u["rank"] for u in sel.universe[:20]] == list(range(1, 21))
    assert [u["symbol"] for u in sel.universe[20:]] == ["SPY", "QQQ"]
    assert all(u["from_full_universe"] for u in sel.universe[:20])
    assert set(sel.or_data) >= set(stocks) | {"SPY", "QQQ"}
    assert sel.baseline["SPY"] == [1] * 14 and "QQQ" not in sel.baseline
    assert sel.counts["requests"] == 1  # 62 symbols → one bars request


async def test_select_carries_premarket_features_on_overlap():
    fu = _fu(5)
    or_vols = {f"S{i:03d}": 400 for i in range(5)}  # RVOL 2.0 for all
    ex = FakeExecutor(or_vols)
    fallback = [{**_item("S002"), "atr14": Decimal("9"), "sector": "Technology",
                 "from_scan": True}]
    sel = await select_full_universe(fu, fallback, {}, D, ex)
    s2 = next(u for u in sel.universe if u["symbol"] == "S002")
    assert s2["sector"] == "Technology" and s2["in_premarket_universe"] is True
    assert s2["atr14"] == Decimal("1.00")  # full-universe statistics win


async def test_select_low_coverage_returns_none():
    fu = _fu(10)
    ex = FakeExecutor({"S000": 400, "S001": 400})  # 20% coverage
    assert await select_full_universe(fu, ETF_ITEMS, {}, D, ex) is None


async def test_select_nothing_above_threshold_returns_none():
    fu = _fu(10)
    ex = FakeExecutor({f"S{i:03d}": 10 for i in range(10)})  # RVOL 0.05
    assert await select_full_universe(fu, ETF_ITEMS, {}, D, ex) is None


# ── premarket preparation ───────────────────────────────────────────────────


def _daily(close: float, vol: int, rng: float, n: int = 30) -> list[dict[str, Any]]:
    out = []
    for i in range(n):
        day = D - timedelta(days=n - i)
        out.append({"t": _ts(day, 0, 0), "o": close, "h": close + rng / 2,
                    "l": close - rng / 2, "c": close, "v": vol})
    return out


async def test_prepare_applies_published_floors_etp_filter_and_baseline_floor():
    assets = [
        {"symbol": s, "id": f"id-{s}", "tradable": True, "status": "active",
         "exchange": "NASDAQ", "class": "us_equity", "name": n}
        for s, n in [("GOOD", "Good Corp"), ("THIN", "Thin Corp"), ("CHEAP", "Cheap Inc"),
                     ("LOWVOL", "Low Vol Inc"), ("LOWATR", "Calm Inc"),
                     ("TQQQ", "ProShares UltraPro QQQ"), ("SPY", "SPDR S&P 500 ETF Trust")]
    ]
    daily = {
        "GOOD": _daily(50, 2_000_000, 2.0), "THIN": _daily(50, 2_000_000, 2.0),
        "CHEAP": _daily(4, 5_000_000, 1.0), "LOWVOL": _daily(50, 900_000, 2.0),
        "LOWATR": _daily(50, 2_000_000, 0.4), "TQQQ": _daily(50, 9_000_000, 3.0),
    }
    ex = FakeExecutor({}, daily=daily, assets=assets,
                      history_vol={"GOOD": 200, "THIN": 10})  # 5-bar OR vol 1000 vs 50
    with patch("app.orb_universe._read_cached_baseline", AsyncMock(return_value={})), \
         patch("app.orb_universe._write_baseline_cache", AsyncMock()):
        fu = await prepare_full_universe(D, ex, feed="iex")
    assert fu is not None
    assert set(fu.eligible) == {"GOOD", "THIN"}  # floors + ETP filter + SPY excluded
    assert fu.rankable == ["GOOD"]  # THIN baseline mean 50 < 200 IEX-share floor
    assert fu.baseline["GOOD"] == [1000] * 14
    assert fu.counts["thin_baseline_dropped"] == 1
    assert "total_s" in fu.timings


async def test_prepare_returns_none_on_error():
    ex = FakeExecutor({})
    ex.get_assets = AsyncMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]
    assert await prepare_full_universe(D, ex) is None


# ── session integration: fallbacks and stream re-subscription ───────────────


def _sess() -> ORBSessionState:
    return ORBSessionState(session_id="sid-1", session_date=D)


class _FakeBegin:
    def __init__(self) -> None:
        self.db = AsyncMock()

    def begin(self):
        outer = self

        class _Ctx:
            async def __aenter__(self_inner):
                return outer.db

            async def __aexit__(self_inner, *a):
                return False

        return _Ctx()


async def _done_task(value: Any) -> asyncio.Task:
    async def _v():
        return value

    t = asyncio.create_task(_v())
    await t
    return t


@pytest.mark.parametrize("case", ["none", "not_done", "raised", "empty"])
async def test_apply_falls_back_to_premarket_universe(case):
    from app.orb_session import _apply_full_universe_selection

    sess = _sess()
    if case == "not_done":
        sess.full_universe_task = asyncio.create_task(asyncio.sleep(10))
    elif case == "raised":
        async def _boom():
            raise TimeoutError

        sess.full_universe_task = asyncio.create_task(_boom())
        await asyncio.sleep(0)
    elif case == "empty":
        sess.full_universe_task = await _done_task(None)
    universe, swb, base = [_item("AAA")], ["AAA"], {"AAA": [1] * 14}
    out = await _apply_full_universe_selection(D, object(), None, universe, swb, base, session=sess)
    assert out == (universe, swb, base, False)
    assert sess.universe_source == "premarket"
    if case == "not_done":
        await asyncio.sleep(0)
        assert sess.full_universe_task.cancelled()


async def test_apply_success_resubscribes_stream_and_persists():
    from app import orb_session
    from app.orb_session import _apply_full_universe_selection

    sess = _sess()
    sess.full_universe_task = await _done_task(_fu(30))
    or_vols = {f"S{i:03d}": 400 for i in range(30)}
    or_vols.update({"SPY": 50, "QQQ": 50})
    ex = FakeExecutor(or_vols)
    stream = AsyncMock()
    fake = _FakeBegin()
    fallback = [_item("OLD1"), *ETF_ITEMS]
    with patch.object(orb_session, "_sessions", fake):
        universe, swb, base, applied = await _apply_full_universe_selection(
            D, ex, stream, fallback, ["OLD1", "SPY", "QQQ"],
            {"OLD1": [1] * 14, "SPY": [10] * 14, "QQQ": [10] * 14}, session=sess,
        )
    assert applied is True and sess.universe_source == "full_universe_rvol"
    assert len([u for u in universe if not u.get("is_etf_floor")]) == 20
    assert swb[-2:] == ["SPY", "QQQ"] and "OLD1" not in swb and len(swb) == 22
    stream.replace_symbols.assert_awaited_once()
    assert stream.replace_symbols.await_args.args[0] == swb
    # 22 orb_universe upserts (restore needs prior_close) + 1 universe_source attribution
    assert fake.db.execute.await_count == 23
    assert sess.session_stats["universe_source"] == "full_universe_rvol"
    assert all(s in sess.or_data for s in swb)


async def test_apply_stream_failure_persists_nothing():
    """replace_symbols raising must leave the DB untouched — persisting first recorded
    universe_source=full_universe_rvol while the session traded the premarket universe."""
    from app import orb_session
    from app.orb_session import _apply_full_universe_selection

    sess = _sess()
    sess.full_universe_task = await _done_task(_fu(30))
    or_vols = {f"S{i:03d}": 400 for i in range(30)}
    or_vols.update({"SPY": 50, "QQQ": 50})
    ex = FakeExecutor(or_vols)
    stream = AsyncMock()
    stream.replace_symbols.side_effect = [RuntimeError("ws down"), None]
    fake = _FakeBegin()
    fallback = [_item("OLD1"), *ETF_ITEMS]
    swb = ["OLD1", "SPY", "QQQ"]
    base = {"OLD1": [1] * 14, "SPY": [10] * 14, "QQQ": [10] * 14}
    with patch.object(orb_session, "_sessions", fake):
        out = await _apply_full_universe_selection(D, ex, stream, fallback, swb, base, session=sess)
    assert out == (fallback, swb, base, False)
    assert fake.db.execute.await_count == 0
    assert sess.universe_source == "premarket"
    assert stream.replace_symbols.await_args.args[0] == swb   # restored to premarket list


async def test_apply_select_timeout_falls_back(monkeypatch):
    from app.orb_session import _apply_full_universe_selection

    sess = _sess()
    sess.full_universe_task = await _done_task(_fu(5))
    ex = FakeExecutor({f"S{i:03d}": 400 for i in range(5)}, latency=1.0)
    monkeypatch.setattr(settings, "ALTOGUARDA_ORB_FULL_UNIVERSE_OR_TIMEOUT_SECONDS", 0.05)
    out = await _apply_full_universe_selection(D, ex, None, [], [], {}, session=sess)
    assert out[3] is False


# ── stream re-subscription ──────────────────────────────────────────────────


class _WS:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))


async def test_stream_replace_symbols_unsubscribes_before_subscribing():
    s = ORBStream(["A", "B", "C"], "k", "s", on_breakout=AsyncMock(), on_status=AsyncMock())
    ws = _WS()
    s._ws = ws  # type: ignore[assignment]
    s._connected = True
    s.status_feed_available = True
    await s.replace_symbols(["B", "D"])
    assert ws.sent == [
        {"action": "unsubscribe", "trades": ["A", "C"], "statuses": ["A", "C"]},
        {"action": "subscribe", "trades": ["D"], "statuses": ["D"]},
    ]
    assert s._symbols == ["B", "D"]


async def test_stream_replace_symbols_offline_and_cap():
    s = ORBStream(["A"], "k", "s", on_breakout=AsyncMock())
    await s.replace_symbols(["X", "Y"])  # not connected: reconnect subscribes new list
    assert s._symbols == ["X", "Y"]
    with pytest.raises(ValueError):
        await s.replace_symbols([f"S{i}" for i in range(31)])


def test_manifest_documents_full_universe_rule():
    rule = alt_orb.RULE_MANIFEST["full_universe_rvol_selection"]
    assert rule[1] == alt_orb.PUBLISHED_RULE
    assert settings.ALTOGUARDA_ORB_FULL_UNIVERSE_RVOL is False  # default OFF
    assert fu_mod.full_universe_enabled() is False


# ── review: sector cap and late-start prep skip ─────────────────────────────


def test_take_top_with_sector_cap_pure():
    ranked = [(f"T{i}", Decimal(10 - i * 0.1)) for i in range(10)] + [("U0", Decimal("1.5"))]
    sector_of = {f"T{i}": "Technology" for i in range(10)}
    top, skipped, unknown = fu_mod.take_top_with_sector_cap(ranked, 8, 6, sector_of)
    assert [s for s, _ in top] == ["T0", "T1", "T2", "T3", "T4", "T5", "U0"]
    assert skipped == ["T6", "T7", "T8", "T9"]
    assert unknown == ["U0"]


async def test_select_applies_six_per_sector_cap_from_all_sector_sources():
    fu = _fu(30)
    # Highest RVOL first: S029 ... S000 (all ≥ 1)
    or_vols = {f"S{i:03d}": 400 + i * 10 for i in range(30)}
    # Sector from eligibility row for S029..S025, from the premarket universe for S024,
    # from the premarket scan map for S023..S020 → 10 Technology names at the top
    for i in range(25, 30):
        fu.eligible[f"S{i:03d}"]["sector"] = "Technology"
    fallback = [{**_item("S024"), "sector": "Technology", "from_scan": True}, *ETF_ITEMS]
    scan_sectors = {f"S{i:03d}": "Technology" for i in range(20, 24)}
    ex = FakeExecutor(or_vols)
    sel = await select_full_universe(fu, fallback, {}, D, ex, sectors=scan_sectors)
    assert sel is not None
    stocks = [u for u in sel.universe if not u.get("is_etf_floor")]
    tech = [u["symbol"] for u in stocks if u.get("sector") == "Technology"]
    assert tech == ["S029", "S028", "S027", "S026", "S025", "S024"]  # capped at 6
    assert len(stocks) == 20
    # The 4 capped names are replaced by the next-best unknown-sector names (uncapped)
    assert [u["symbol"] for u in stocks[6:]] == [f"S{i:03d}" for i in range(19, 5, -1)]
    assert sel.counts["sector_cap_skipped"] == 4 and sel.counts["unknown_sector"] == 14
    assert [u["rank"] for u in stocks] == list(range(1, 21))


async def test_select_unknown_sectors_uncapped():
    fu = _fu(25)
    ex = FakeExecutor({f"S{i:03d}": 400 for i in range(25)})
    sel = await select_full_universe(fu, [], {}, D, ex)
    assert sel is not None and len(sel.universe) == 20
    assert sel.counts["sector_cap_skipped"] == 0 and sel.counts["unknown_sector"] == 20


@pytest.mark.parametrize("hh,mm,late", [(8, 0, False), (8, 59, False), (9, 0, True),
                                        (9, 20, True)])
def test_prep_start_cutoff_0900_et(hh, mm, late):
    now = datetime.combine(D, time(hh, mm), tzinfo=ET)
    assert fu_mod.prep_start_too_late(D, now) is late


async def test_late_start_skips_full_universe_prep(monkeypatch):
    from app import orb_session

    sess = _sess()
    monkeypatch.setattr(settings, "ALTOGUARDA_ORB_FULL_UNIVERSE_RVOL", True)
    monkeypatch.setattr(orb_session, "prep_start_too_late", lambda _d: True)
    prep = AsyncMock()
    monkeypatch.setattr(orb_session, "prepare_full_universe", prep)
    # Stop right after the prep decision: the premarket build is not under test here.
    monkeypatch.setattr(orb_session, "_fetch_premarket_scan_symbols",
                        AsyncMock(side_effect=RuntimeError("stop")))
    with pytest.raises(RuntimeError, match="stop"):
        await orb_session._build_fresh_universe(D, object(), session=sess)
    assert sess.full_universe_task is None
    prep.assert_not_called()


async def test_early_start_schedules_full_universe_prep(monkeypatch):
    from app import orb_session

    sess = _sess()
    monkeypatch.setattr(settings, "ALTOGUARDA_ORB_FULL_UNIVERSE_RVOL", True)
    monkeypatch.setattr(orb_session, "prep_start_too_late", lambda _d: False)
    monkeypatch.setattr(orb_session, "prepare_full_universe", AsyncMock(return_value=None))
    monkeypatch.setattr(orb_session, "_fetch_premarket_scan_symbols",
                        AsyncMock(side_effect=RuntimeError("stop")))
    with pytest.raises(RuntimeError, match="stop"):
        await orb_session._build_fresh_universe(D, object(), session=sess)
    assert sess.full_universe_task is not None
    await sess.full_universe_task


# ── sector reference map: cap coverage beyond the premarket scan ────────────


async def test_select_uses_sector_map_for_names_outside_scan(monkeypatch):
    fu = _fu(30)
    # 10 Technology names at the top known ONLY via the reference map
    ref = {f"S{i:03d}": "Electronic Technology" for i in range(20, 30)}
    ref.update({f"S{i:03d}": "Finance" for i in range(0, 20)})
    monkeypatch.setattr(fu_mod, "load_sector_map", lambda *a, **k: ref)
    ex = FakeExecutor({f"S{i:03d}": 400 + i * 10 for i in range(30)})
    sel = await select_full_universe(fu, [], {}, D, ex)
    assert sel is not None
    stocks = [u["symbol"] for u in sel.universe if not u.get("is_etf_floor")]
    assert stocks[:6] == ["S029", "S028", "S027", "S026", "S025", "S024"]
    assert all(s not in stocks for s in ("S023", "S022", "S021", "S020"))  # capped
    assert len(stocks) == 12                           # 6 tech + 6 Finance
    assert sel.counts["sector_cap_skipped"] == 4 + 14  # 4 tech + 14 Finance beyond 6
    assert sel.counts["unknown_sector"] == 0


async def test_unknown_bucket_capped_when_map_loaded(monkeypatch):
    fu = _fu(25)
    monkeypatch.setattr(fu_mod, "load_sector_map", lambda *a, **k: {"OTHER": "Finance"})
    ex = FakeExecutor({f"S{i:03d}": 400 for i in range(25)})
    sel = await select_full_universe(fu, [], {}, D, ex)
    assert sel is not None
    assert sel.counts["unknown_sector"] == 6     # new listings share one capped bucket


def test_load_sector_map_reads_checked_in_file_and_tolerates_missing(tmp_path):
    loader = _REAL_LOAD_SECTOR_MAP.__wrapped__
    m = loader(fu_mod.SECTOR_MAP_PATH)
    assert len(m) > 1000 and m.get("NVDA")      # checked-in snapshot is populated
    assert loader(tmp_path / "missing.json") == {}
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert loader(bad) == {}
