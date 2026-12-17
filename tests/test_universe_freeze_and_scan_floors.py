"""Universe: 09:25 ET freeze from the latest scan, sector cap, RULE_MANIFEST pass-1 floors,
premarket None-RVOL / percent-gap handling."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest

from app.orb_scan import _filter_scan_candidates_by_tv_data, _rank_scan_universe_by_catalyst
from app.research import alt_orb


def _row(sym, close="50", atr="1.00", adv="2000000", gap="3.0", rvol=None, sector=None):
    r = {"symbol": sym, "close": close, "atr": atr, "avg_volume_10d": adv,
         "gap_pct": gap, "relative_volume": rvol}
    if sector is not None:
        r["sector"] = sector
    return r


# ── Pass-1 floors (PUBLISHED_RULE universe_adv_min_shares / universe_atr_min) ──


def test_manifest_rows_present():
    assert alt_orb.RULE_MANIFEST["universe_freeze_et"][0] == "09:25"
    assert alt_orb.RULE_MANIFEST["max_names_per_sector"][0] == 6
    assert alt_orb.RULE_MANIFEST["universe_adv_min_shares"][0] == 1_000_000
    assert alt_orb.RULE_MANIFEST["universe_atr_min"][0] == Decimal("0.50")


@pytest.mark.parametrize(
    "adv,atr,close,kept",
    [
        ("999999", "1.00", "50", False),   # below 1M ADV (old 300k floor would keep)
        ("1000000", "1.00", "50", True),   # exactly 1M kept (>=)
        ("2000000", "0.50", "50", False),  # ATR must be > $0.50 (old floor $0.10)
        ("2000000", "0.51", "50", True),
        ("2000000", "1.00", "5.00", False),  # price must be > $5
        ("2000000", "1.00", "5.01", True),
    ],
)
def test_pass1_floors(adv, atr, close, kept):
    out = _filter_scan_candidates_by_tv_data([_row("X", close=close, atr=atr, adv=adv)])
    assert (len(out) == 1) is kept


def test_premarket_none_rvol_skips_floor_and_gap_percent_converted():
    out = _filter_scan_candidates_by_tv_data([_row("X", gap="3.5", rvol=None)])
    assert out[0]["tv_rvol"] is None
    assert out[0]["gap_pct"] == Decimal("0.035")
    # a present-but-low RVOL is still rejected
    assert _filter_scan_candidates_by_tv_data([_row("Y", rvol="0.5")]) == []


# ── Sector concentration cap ────────────────────────────────────────────────


def _tv(sym, gap, adv, sector):
    return {"symbol": sym, "prior_close": Decimal("50"), "atr14": Decimal("1"),
            "adv_shares": Decimal("2000000"), "adv20": Decimal(adv),
            "gap_pct": Decimal(gap), "tv_rvol": None, "sector": sector}


def test_sector_cap_six_per_sector_across_gap_and_adv_slots():
    rows = (
        [_tv(f"T{i}", "0.10", 1000 - i, "Technology") for i in range(5)]       # gap stocks
        + [_tv(f"N{i}", "0.00", 900 - i, "Technology") for i in range(4)]      # non-gap tech
        + [_tv(f"H{i}", "0.05", 500 - i, "Health Technology") for i in range(2)]
        + [_tv("U0", "0.00", 100, None)]                                       # no sector
    )
    out = _rank_scan_universe_by_catalyst(rows, {})
    syms = [u["symbol"] for u in out]
    assert syms == ["T0", "T1", "T2", "T3", "T4", "H0", "H1", "N0", "U0"]
    assert sum(1 for u in out if u["sector"] == "Technology") == 6
    assert [u["rank"] for u in out] == list(range(1, 10))


def test_sector_cap_skipped_gracefully_without_sector_field():
    rows = [_tv(f"T{i}", "0.10", 1000 - i, None) for i in range(10)]
    out = _rank_scan_universe_by_catalyst(rows, {})
    assert len(out) == 10


def test_sector_carried_from_scan_row():
    out = _filter_scan_candidates_by_tv_data([_row("X", sector=" Technology ")])
    assert out[0]["sector"] == "Technology"
    assert _filter_scan_candidates_by_tv_data([_row("Y", sector="")])[0]["sector"] is None


# ── 09:25 freeze ────────────────────────────────────────────────────────────

D = date(2026, 12, 16)
PROV = [{"symbol": "EARLY"}]
PROV_SCAN = [{"symbol": "EARLY"}]


def _now(h, m):
    from datetime import time

    from app.orb_utilities import _et
    return _et(D, time(h, m))


class _Clock:
    def __init__(self, t):
        self.t = t

    def now(self, tz=None):
        return self.t


async def _refreeze(now, fetch, build):
    from app import orb_session

    clock = _Clock(now)
    with patch.object(orb_session, "datetime", clock), \
         patch.object(orb_session, "_wait_until", new=AsyncMock()) as wait, \
         patch.object(orb_session, "_fetch_premarket_scan_symbols", new=fetch), \
         patch.object(orb_session, "build_universe_from_premarket_scan", new=build):
        res = await orb_session._refreeze_universe_from_latest_scan(
            D, AsyncMock(), "iex", PROV, PROV_SCAN
        )
    return res, wait


@pytest.mark.asyncio
async def test_freeze_waits_until_0925_and_uses_latest_scan():
    latest = [{"symbol": "LATE"}]
    fetch = AsyncMock(return_value=latest)
    build = AsyncMock(return_value=[{"symbol": "LATE"}])
    (universe, scan), wait = await _refreeze(_now(8, 20), fetch, build)
    assert universe == [{"symbol": "LATE"}] and scan == latest
    target = wait.await_args.args[0]
    assert target.astimezone(alt_orb.ET).strftime("%H:%M") == "09:25"
    fetch.assert_awaited_once_with("2026-12-16")


@pytest.mark.asyncio
async def test_freeze_falls_back_to_provisional_when_scan_unavailable():
    fetch = AsyncMock(return_value=[])
    build = AsyncMock()
    (universe, scan), _ = await _refreeze(_now(8, 20), fetch, build)
    assert (universe, scan) == (PROV, PROV_SCAN)
    build.assert_not_awaited()


@pytest.mark.asyncio
async def test_freeze_falls_back_when_rebuild_empty_or_raises():
    (u, s), _ = await _refreeze(_now(8, 20), AsyncMock(return_value=[{"symbol": "Z"}]),
                                AsyncMock(return_value=[]))
    assert (u, s) == (PROV, PROV_SCAN)
    (u, s), _ = await _refreeze(_now(8, 20), AsyncMock(side_effect=RuntimeError("down")),
                                AsyncMock())
    assert (u, s) == (PROV, PROV_SCAN)


@pytest.mark.asyncio
async def test_freeze_after_0925_keeps_provisional_without_refetch():
    fetch = AsyncMock()
    (universe, scan), wait = await _refreeze(_now(9, 27), fetch, AsyncMock())
    assert (universe, scan) == (PROV, PROV_SCAN)
    fetch.assert_not_awaited()
    wait.assert_not_awaited()


def test_clock_helper_sanity():
    assert _now(9, 25).astimezone(UTC) == datetime(2026, 12, 16, 14, 25, tzinfo=UTC)
