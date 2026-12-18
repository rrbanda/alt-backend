"""2026-12-18 strategy review / adversarial audit fixes (synthetic data)."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import settings
from app.execution.intents import ORBSessionState
from app.research import alt_orb

D = date(2030, 1, 3)


# ── thin-scan top-up ─────────────────────────────────────────────────────────

def _u(sym, etf=False, scan=True):
    return {"symbol": sym, "is_etf_floor": etf, "from_scan": scan}


async def test_top_up_fills_thin_universe_from_adv_without_duplicates(monkeypatch):
    from app import orb_session
    monkeypatch.setattr(settings, "ALTOGUARDA_ORB_MIN_STOCK_UNIVERSE", 5)
    adv = [_u(s, scan=False) for s in ("AAAA", "BBBB", "CCCC", "DDDD", "EEEE", "FFFF")]
    build = AsyncMock(return_value=adv)
    monkeypatch.setattr(orb_session, "build_universe", build)
    cache: list = []
    out = await orb_session._top_up_thin_universe([_u("AAAA"), _u("SPY", etf=True)], D, MagicMock(),
                                                  "iex", cache)
    stocks = [u["symbol"] for u in out if not u["is_etf_floor"]]
    assert stocks == ["AAAA", "BBBB", "CCCC", "DDDD", "EEEE"]       # AAAA not duplicated
    assert cache == adv
    # cached: no second fetch
    await orb_session._top_up_thin_universe([_u("AAAA")], D, MagicMock(), "iex", cache)
    build.assert_awaited_once()


async def test_top_up_noop_when_broad_or_disabled_and_fails_open(monkeypatch):
    from app import orb_session
    build = AsyncMock(side_effect=RuntimeError("alpaca down"))
    monkeypatch.setattr(orb_session, "build_universe", build)
    monkeypatch.setattr(settings, "ALTOGUARDA_ORB_MIN_STOCK_UNIVERSE", 2)
    broad = [_u("AAAA"), _u("BBBB")]
    assert await orb_session._top_up_thin_universe(broad, D, MagicMock(), "iex") == broad
    build.assert_not_awaited()
    monkeypatch.setattr(settings, "ALTOGUARDA_ORB_MIN_STOCK_UNIVERSE", 20)
    thin = [_u("AAAA")]
    assert await orb_session._top_up_thin_universe(thin, D, MagicMock(), "iex") == thin   # fail open
    monkeypatch.setattr(settings, "ALTOGUARDA_ORB_MIN_STOCK_UNIVERSE", 0)
    assert await orb_session._top_up_thin_universe(thin, D, MagicMock(), "iex") == thin


# ── VIX stress: spikes only ──────────────────────────────────────────────────

def test_backtest_vix_stress_is_spike_only():
    from backtest.live_entry import vix_stress
    d = date(2030, 1, 10)
    up = [(d - timedelta(days=2), 20.0), (d - timedelta(days=1), 21.2)]       # +6 %
    down = [(d - timedelta(days=2), 21.5), (d - timedelta(days=1), 19.46)]    # -9.5 %
    assert vix_stress(up, d) is True
    assert vix_stress(down, d) is False


async def test_live_vix_stress_ignores_drops():
    from app import orb_session
    sess = ORBSessionState(session_id="s", session_date=D)
    bars = {"VIXY": [{"c": 21.49}, {"c": 19.46}]}

    async def fake_bars(executor, syms, sd, n):
        return bars if syms == ["VIXY"] else {"SPY": [{"c": 100.0}, {"c": 101.0}]}
    with patch.object(orb_session, "fetch_daily_bars", fake_bars):
        await orb_session._check_spy_regime(MagicMock(), D, session=sess)
    assert sess.vix_stress is False
    bars["VIXY"] = [{"c": 20.0}, {"c": 21.5}]
    with patch.object(orb_session, "fetch_daily_bars", fake_bars):
        await orb_session._check_spy_regime(MagicMock(), D, session=sess)
    assert sess.vix_stress is True


# ── paused tier levers (deployed config) ─────────────────────────────────────

def test_deployed_config_runs_every_ai_lever():
    from pathlib import Path

    import yaml
    cm = next(d for d in yaml.safe_load_all(Path("kube/configmap.yaml").read_text()) if d)
    assert cm["data"]["ALT_AGI_LEVERS_DISABLED"] == ""          # all alt-agi levers active
    assert cm["data"]["ALT_AGI_LEVERS_ENABLED"] == "true"


# ── playbook validator bounds ────────────────────────────────────────────────

@pytest.mark.parametrize("values", [
    {"eod_liquidation_min_before_close": 1},
    {"eod_liquidation_min_before_close": 31},
    {"entry_cutoff_min_before_close": 29},
    {"entry_cutoff_min_before_close": 10**9},
])
def test_live_playbook_bounds_match_catalog(values):
    assert alt_orb.validate_playbook_values(values)
    assert alt_orb.session_rules(values) == (alt_orb.BASE_RULES, {})


# ── predicted-return guard ───────────────────────────────────────────────────

def test_hostile_predicted_return_is_ignored_not_raised():
    from app.orb_entry import _pred_return_scale
    assert _pred_return_scale("1e1000002") is None
    assert _pred_return_scale(3.0) == Decimal("1.2")


# ── restart safety ───────────────────────────────────────────────────────────

def test_start_catalyst_veto_poll_helper(monkeypatch):
    from app import orb_session
    sess = ORBSessionState(session_id="s", session_date=D)
    assert orb_session.start_catalyst_veto_poll(session=sess) is False      # no consumer
    sess.intel_consumer = MagicMock(api_configured=True)
    off = ORBSessionState(session_id="s", session_date=D, agi_levers_disabled=frozenset({"catalyst_veto"}))
    off.intel_consumer = sess.intel_consumer
    assert orb_session.start_catalyst_veto_poll(session=off) is False


async def test_catalyst_poll_starts_on_restore_path():
    import inspect

    from app import orb_restore
    src = inspect.getsource(orb_restore)
    assert "start_catalyst_veto_poll(session=sess)" in src


async def _restore_with(stats_map, rules=None):
    from app.orb_restore import _restore_session_state_from_db
    rows = MagicMock(mappings=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[]))))
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[rows, rows, rows])

    async def _scalar(stmt, _params=None):
        for key, val in stats_map.items():
            if f"'{key}'" in str(stmt):
                return val
        return None
    db.scalar = _scalar
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    sess = ORBSessionState(session_id="sid", session_date=D)
    if rules is not None:
        sess.rules = rules
    with patch("app.orb_restore._sessions", return_value=ctx):
        await _restore_session_state_from_db("sid", session=sess)
    return sess


async def test_restore_keeps_the_sessions_playbook():
    close = datetime(2030, 1, 3, 21, 0, tzinfo=UTC)
    sess = await _restore_with({"regime_playbook": {"condition": "vix_stress",
                                                     "values": {"eod_liquidation_min_before_close": 25}}})
    assert alt_orb.eod_liquidation_time(close, sess.rules) == close - timedelta(minutes=25)
    assert sess.session_stats["regime_playbook"]["condition"] == "vix_stress"
    # a session that ran WITHOUT a playbook stays on base rules after restart, even when
    # today's regime check picked one at startup
    today = alt_orb.session_rules({"eod_liquidation_min_before_close": 25})[0]
    sess = await _restore_with({"regime_playbook": "null"}, rules=today)
    assert sess.rules is alt_orb.BASE_RULES
    assert alt_orb.eod_liquidation_time(close, sess.rules) == close - timedelta(
        minutes=alt_orb.RULE_MANIFEST["eod_liquidation_min_before_close"][0])


# ── consumer reasons cap ─────────────────────────────────────────────────────

async def test_catalyst_reasons_are_bounded(monkeypatch):
    from app.services.intelligence_consumer import IntelligenceConsumer
    c = IntelligenceConsumer.__new__(IntelligenceConsumer)
    c._base, c._token, c._mode, c.api_configured = "http://agi", "t", "active_paper", True

    async def fake_get(path, params=None, timeout=None):
        return {"symbols": {"AAAA": {"veto": True, "reasons": [f"R{i:03d}" + "X" * 100 for i in range(50)]}}}
    monkeypatch.setattr(c, "_get", fake_get)
    out = await c.fetch_catalyst_vetoes("2030-01-03", ["AAAA"])
    assert len(out["AAAA"]) == 8 and all(len(r) <= 40 for r in out["AAAA"])
