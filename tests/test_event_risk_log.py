"""LOG-ONLY alt-agi eligibility + event calendar (app/orb_event_risk_log.py).

Owner decision 2026-12-16: the gate is log-only — these tests prove the snapshot is
recorded, fails open, and never changes the universe, entry gate or order quantities.
Response shapes mirror alt-agi alt_agi/api/event_risk.py ``_published()``.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app import orb_event_risk_log as erl
from app import orb_session
from app.config import settings
from app.execution.intents import AccountState, ORBSessionState
from app.services.intelligence_consumer import EligibilityFetch, IntelligenceConsumer

D = date(2026, 12, 16)
SD = D.isoformat()
_REAL_PERSIST = erl._persist


def _row(sym: str, eligible: bool, reasons: list[str], halt: str = "NOT_HALTED",
         tier: str = "TIER_1", split: bool = False) -> dict[str, Any]:
    return {"symbol": sym, "eligible": eligible, "reasons": reasons, "halt_status": halt,
            "liquidity_tier": tier, "split_within_2_sessions": split, "data_complete": True}


ROWS = [
    _row("NVDA", True, []),
    _row("HALT", False, ["HALTED"], halt="HALTED"),
    _row("SPLT", False, ["SPLIT_WITHIN_2_SESSIONS", "EX_DIVIDEND_TODAY"], split=True),
]


def _elig_resp(rows=ROWS, status="COMPLETE", published=True, session_date=SD) -> dict:
    return {"available": True, "published": published, "session_date": session_date,
            "intelligence_id": f"eligibility-{session_date}", "status": status,
            "eligibility": {"session_date": session_date, "symbols": rows,
                            "eligible_count": 1, "ineligible_count": 2, "sources": []},
            "limitations": [], "source_type": "PUBLIC_OBSERVATION"}


def _cal_resp(published=True) -> dict:
    return {"available": True, "published": published, "session_date": SD,
            "intelligence_id": f"event-calendar-{SD}", "status": "COMPLETE",
            "event_calendar": {
                "session_date": SD, "is_trading_day": True, "is_early_close": False,
                "session_close_et": "16:00", "high_importance_in_session": True,
                "high_importance_premarket": False,
                "market_events": [{"event_type": "FOMC_DECISION", "time_et": "14:00",
                                   "importance": "HIGH", "during_regular_session": True,
                                   "title": "FOMC", "source": "fed"}],
                "earnings": [{"symbol": "NVDA", "timing": "BMO", "affects_session_open": True,
                              "report_date": SD, "source": "nasdaq"}],
                "symbols_checked": ["NVDA"], "sources": []},
            "limitations": [], "source_type": "PUBLIC_OBSERVATION"}


class _Consumer:
    api_configured = True

    def __init__(self, elig: Any = None, cal: Any = None, delay: float = 0.0,
                 legacy: EligibilityFetch | None = None) -> None:
        self.elig, self.cal, self.delay, self.legacy = elig, cal, delay, legacy
        self.calls: list[tuple[str, str]] = []

    async def fetch_market_data_record(self, kind: str, session_date: str) -> Any:
        self.calls.append((kind, session_date))
        if self.delay:
            await asyncio.sleep(self.delay)
        val = self.elig if kind == "eligibility" else self.cal
        if isinstance(val, Exception):
            raise val
        return val

    async def fetch_eligibility(self, session_date: str) -> EligibilityFetch:
        # the (opt-in) enforcing path's fetch — would exclude HALT/SPLT if it were on
        return self.legacy or EligibilityFetch(status="MISSING")


@pytest.fixture
def warnings_log():
    lg = logging.getLogger("app.orb_event_risk_log")
    records: list[logging.LogRecord] = []

    class _H(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    h = _H(level=logging.DEBUG)
    prev = lg.disabled, lg.level
    lg.disabled = False
    lg.setLevel(logging.DEBUG)
    lg.addHandler(h)
    try:
        yield records
    finally:
        lg.removeHandler(h)
        lg.disabled, lg.level = prev


@pytest.fixture(autouse=True)
def _no_db(monkeypatch):
    monkeypatch.setattr(erl, "_persist", AsyncMock())


def _sess(consumer: Any) -> ORBSessionState:
    s = ORBSessionState(session_id="sid-1", session_date=D)
    s.intel_consumer = consumer
    return s


def _enforced(records: list[logging.LogRecord]) -> list[str]:
    return [r.getMessage() for r in records
            if r.levelno == logging.INFO and "eligibility excluded (enforced)" in r.getMessage()]


def _would_block(records: list[logging.LogRecord]) -> list[str]:
    return [r.getMessage() for r in records
            if r.levelno == logging.WARNING and "would-block (log-only)" in r.getMessage()]


async def test_success_records_symbols_flags_enforced_by_default(warnings_log):
    """Default (exclusions on): hard-reason ineligibles are logged INFO enforced."""
    sess = _sess(_Consumer(_elig_resp(), _cal_resp()))
    snap = await erl.log_event_risk(D, "freeze_0925", ["NVDA", "HALT", "SPLT", "MISS"], sess)

    assert sess.session_stats["event_risk"]["freeze_0925"] is snap
    assert snap["event_calendar_mode"] == "LOG_ONLY"
    assert snap["eligibility_enforcement"] == "ENFORCED"
    assert snap["eligibility"]["status"] == "OK"
    assert snap["eligibility"]["record_status"] == "COMPLETE"
    assert snap["symbols"]["NVDA"]["eligible"] is True
    assert snap["symbols"]["HALT"] == {
        "eligible": False, "reasons": ["HALTED"], "blocking_reasons": ["HALTED"],
        "halt_status": "HALTED", "liquidity_tier": "TIER_1", "split_within_2_sessions": False}
    assert snap["symbols"]["SPLT"]["blocking_reasons"] == ["SPLIT_WITHIN_2_SESSIONS"]
    assert snap["symbols"]["MISS"] == {"status": erl.NOT_ASSESSED}
    assert snap["enforced"] == ["HALT", "SPLT"] and snap["would_block"] == []
    cal = snap["event_calendar"]
    assert cal["status"] == "OK" and cal["high_importance_in_session"] is True
    assert cal["high_importance_premarket"] is False and cal["is_early_close"] is False
    assert cal["market_events"][0]["event_type"] == "FOMC_DECISION"
    assert cal["earnings"] == [{"symbol": "NVDA", "timing": "BMO", "affects_session_open": True}]

    msgs = _enforced(warnings_log)
    assert len(msgs) == 2 and "symbol=HALT" in msgs[0] and "symbol=SPLT" in msgs[1]
    assert not _would_block(warnings_log)
    erl._persist.assert_awaited_once()

    view = erl.symbol_event_risk(snap, "nvda")
    assert view["earnings_affects_session_open"] is True
    assert view["high_importance_in_session"] is True


async def test_exclusions_off_logs_would_block_warning(monkeypatch, warnings_log):
    monkeypatch.setattr(settings, "ALTOGUARDA_ORB_ELIGIBILITY_EXCLUSIONS", False)
    sess = _sess(_Consumer(_elig_resp(), _cal_resp()))
    snap = await erl.log_event_risk(D, "freeze_0925", ["NVDA", "HALT", "SPLT"], sess)
    assert snap["eligibility_enforcement"] == "LOG_ONLY"
    assert snap["enforced"] == [] and snap["would_block"] == ["HALT", "SPLT"]
    msgs = _would_block(warnings_log)
    assert len(msgs) == 2 and "symbol=HALT" in msgs[0]
    assert not _enforced(warnings_log)


async def test_non_hard_reason_is_would_block_even_when_enforcing(warnings_log):
    """PRICE_BELOW_MIN is not a default hard reason: the worker does not exclude it."""
    rows = [_row("PNNY", False, ["PRICE_BELOW_MIN"])]
    sess = _sess(_Consumer(_elig_resp(rows), _cal_resp()))
    snap = await erl.log_event_risk(D, "freeze_0925", ["PNNY"], sess)
    assert snap["enforced"] == [] and snap["would_block"] == ["PNNY"]
    assert len(_would_block(warnings_log)) == 1


async def test_published_path_only_no_live_param():
    c = IntelligenceConsumer("http://agi:8090", "tok", mode="disabled")
    c._get = AsyncMock(return_value=_elig_resp())
    await c.fetch_market_data_record("eligibility", SD)
    await c.fetch_market_data_record("event-calendar", SD)
    assert [call.args for call in c._get.await_args_list] == [
        ("/v1/market-data/eligibility", {"session_date": SD}),
        ("/v1/market-data/event-calendar", {"session_date": SD}),
    ]


async def test_unpublished_on_demand_response_is_not_used(warnings_log):
    sess = _sess(_Consumer(_elig_resp(published=False), _cal_resp(published=False)))
    snap = await erl.log_event_risk(D, "freeze_0925", ["HALT"], sess)
    assert snap["eligibility"]["status"] == "NOT_PUBLISHED"
    assert snap["event_calendar"]["status"] == "NOT_PUBLISHED"
    assert snap["symbols"]["HALT"] == {"status": "unavailable:NOT_PUBLISHED"}
    assert snap["would_block"] == [] and not _would_block(warnings_log)


async def test_stale_session_date_is_not_used():
    sess = _sess(_Consumer(_elig_resp(session_date="2026-12-15"), _cal_resp()))
    snap = await erl.log_event_risk(D, "freeze_0925", ["HALT"], sess)
    assert snap["eligibility"]["status"] == "STALE" and snap["would_block"] == []


async def test_alt_agi_down_fails_open(warnings_log):
    down = httpx.ConnectError("connection refused")
    sess = _sess(_Consumer(down, down))
    snap = await erl.log_event_risk(D, "freeze_0925", ["NVDA", "HALT"], sess)
    assert snap["eligibility"]["status"] == "UNAVAILABLE"
    assert snap["event_calendar"]["status"] == "UNAVAILABLE"
    assert snap["symbols"]["HALT"] == {"status": "unavailable:UNAVAILABLE"}
    assert snap["would_block"] == [] and not _would_block(warnings_log)
    assert any("event_risk_unavailable" in r.getMessage() for r in warnings_log)


async def test_timeout_fails_open(monkeypatch):
    monkeypatch.setattr(erl, "EVENT_RISK_FETCH_TIMEOUT_SECONDS", 0.01)
    sess = _sess(_Consumer(_elig_resp(), _cal_resp(), delay=1.0))
    snap = await erl.log_event_risk(D, "freeze_0925", ["HALT"], sess)
    assert snap["eligibility"]["status"] == "TIMEOUT"
    assert snap["event_calendar"]["status"] == "TIMEOUT"
    assert snap["would_block"] == []


@pytest.mark.parametrize("consumer", [None, MagicMock(spec=[]), IntelligenceConsumer("", "")])
async def test_not_configured_fails_open(consumer):
    snap = await erl.log_event_risk(D, "freeze_0925", ["HALT"], _sess(consumer))
    assert snap["eligibility"]["status"] == "NOT_CONFIGURED"


async def test_malformed_response_fails_open():
    sess = _sess(_Consumer(["not", "an", "object"], {"published": True, "event_calendar": 7}))
    snap = await erl.log_event_risk(D, "freeze_0925", ["HALT"], sess)
    assert snap["eligibility"]["status"] == "MALFORMED"
    assert snap["event_calendar"]["status"] == "MALFORMED"


async def test_insufficient_data_record_is_logged_with_note(warnings_log):
    rows = [_row("NVDA", True, ["HALT_STATUS_UNKNOWN"], halt="UNKNOWN"),
            _row("THIN", False, ["ILLIQUID", "HALT_STATUS_UNKNOWN"], halt="UNKNOWN",
                 tier="ILLIQUID")]
    sess = _sess(_Consumer(_elig_resp(rows, status="INSUFFICIENT_DATA"), _cal_resp()))
    snap = await erl.log_event_risk(D, "freeze_0925", ["NVDA", "THIN"], sess)
    assert snap["eligibility"]["status"] == "OK"
    assert snap["eligibility"]["record_status"] == "INSUFFICIENT_DATA"
    assert "INSUFFICIENT_DATA" in snap["eligibility"]["note"]
    assert snap["symbols"]["NVDA"]["halt_status"] == "UNKNOWN"
    assert snap["enforced"] == ["THIN"]
    assert "record_status=INSUFFICIENT_DATA" in _enforced(warnings_log)[0]


async def test_symbol_missing_from_assessment_is_not_assessed():
    sess = _sess(_Consumer(_elig_resp(), _cal_resp()))
    snap = await erl.log_event_risk(D, "candidate_freeze", ["AAPL"], sess)
    assert snap["symbols"] == {"AAPL": {"status": erl.NOT_ASSESSED}}
    assert snap["would_block"] == []
    assert erl.symbol_event_risk(snap, "AAPL")["eligibility"] == {"status": erl.NOT_ASSESSED}


async def test_never_raises_on_broken_session():
    broken = MagicMock()
    broken.intel_consumer = _Consumer(_elig_resp(), _cal_resp())
    broken.session_stats = None  # setdefault on None → AttributeError, swallowed
    assert await erl.log_event_risk(D, "freeze_0925", ["HALT"], broken) == {}


async def test_persist_failure_is_swallowed(monkeypatch):
    monkeypatch.setattr(erl, "_persist", _REAL_PERSIST)
    sess = _sess(_Consumer(_elig_resp(), _cal_resp()))
    broken_db = MagicMock(begin=MagicMock(side_effect=RuntimeError("db down")))
    with patch.object(erl, "_sessions", broken_db):
        snap = await erl.log_event_risk(D, "freeze_0925", ["HALT"], sess)
    assert snap["enforced"] == ["HALT"]


# ── proof: universe, entry gate and order quantities are unchanged ──────────


def _u(sym: str) -> dict[str, Any]:
    return {"symbol": sym, "asset_id": f"id-{sym}", "atr14": Decimal("1"), "adv20": Decimal("1e8"),
            "prior_close": Decimal("50"), "rank": 1, "from_scan": True}


UNIVERSE = ["NVDA", "HALT", "SPLT", "AAPL"]


@pytest.mark.parametrize("enforce", [True, False])
async def test_freeze_recording_does_not_change_enforcement(monkeypatch, warnings_log, enforce):
    """Recording is observe-only: with exclusions on (default) the universe / entry gate are
    exactly the enforcing path's result and the dropped names are logged enforced; with
    exclusions off nothing is excluded and the names are logged would-block (log-only)."""
    monkeypatch.setattr(settings, "ALTOGUARDA_ORB_ELIGIBILITY_EXCLUSIONS", enforce)
    legacy = EligibilityFetch(status="OK", intelligence_id="e", record_status="COMPLETE",
                              symbols={"HALT": (False, ["HALTED"]),
                                       "SPLT": (False, ["SPLIT_WITHIN_2_SESSIONS"])})
    sess = _sess(_Consumer(_elig_resp(), _cal_resp(), legacy=legacy))
    monkeypatch.setattr(settings, "ALTOGUARDA_ORB_FULL_UNIVERSE_RVOL", False)
    monkeypatch.setattr(orb_session, "_fetch_premarket_scan_symbols",
                        AsyncMock(return_value=[{"symbol": s} for s in UNIVERSE]))
    monkeypatch.setattr(orb_session, "build_universe_from_premarket_scan",
                        AsyncMock(return_value=[_u(s) for s in UNIVERSE]))

    async def _refreeze(_d, _e, _f, prov, prov_scan):
        return prov, prov_scan

    async def _baseline(symbols, *_a, **_k):
        return {s: [1000] * 14 for s in symbols}

    monkeypatch.setattr(orb_session, "_refreeze_universe_from_latest_scan", _refreeze)
    monkeypatch.setattr(orb_session, "_add_etf_floor_to_universe", AsyncMock())
    monkeypatch.setattr(orb_session, "attach_iex_volume_share", AsyncMock())
    monkeypatch.setattr(orb_session, "fetch_or_baseline", _baseline)
    monkeypatch.setattr(orb_session, "_persist_session_and_scan", AsyncMock())
    monkeypatch.setattr(orb_session, "_persist_eligibility_stats", AsyncMock())

    universe, swb, _bl = await orb_session._build_fresh_universe(D, object(), session=sess)
    await asyncio.gather(*list(sess.background_tasks))

    expected = ["NVDA", "AAPL"] if enforce else UNIVERSE
    assert [u["symbol"] for u in universe] == expected
    assert swb == expected
    snap = sess.session_stats["event_risk"]["freeze_0925"]
    if enforce:
        assert set(sess.eligibility_excluded) == {"HALT", "SPLT"}
        assert snap["enforced"] == ["HALT", "SPLT"] and snap["would_block"] == []
        assert len(_enforced(warnings_log)) == 2 and not _would_block(warnings_log)
    else:
        assert sess.eligibility_excluded == {} and sess.eligibility_dropped == set()
        assert snap["enforced"] == [] and snap["would_block"] == ["HALT", "SPLT"]
        assert len(_would_block(warnings_log)) == 2 and not _enforced(warnings_log)
    assert snap["event_calendar"]["high_importance_in_session"] is True

    from app.orb_risk import KillSwitch, check_entry_allowed
    account = AccountState(id="A", account_number="A", equity=Decimal("100000"),
                           cash=Decimal("100000"), buying_power=Decimal("400000"))
    with patch("app.orb_risk.read_kill_switch", new_callable=AsyncMock,
               return_value=KillSwitch()), \
         patch("app.orb_risk.is_macro_blackout_day", return_value=None):
        assert await check_entry_allowed("HALT", account, sess) == (
            "ELIGIBILITY_EXCLUDED:HALTED" if enforce else None)
        # event-calendar flags (high_importance_in_session=True) never block
        assert await check_entry_allowed("NVDA", account, sess) is None


async def test_attribution_quantities_unchanged_and_event_risk_logged(warnings_log):
    from app import orb_persist_entry

    sess = _sess(_Consumer(_elig_resp(), _cal_resp()))
    await erl.log_event_risk(D, "candidate_freeze", ["HALT"], sess)

    db = AsyncMock()
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    with patch.object(orb_persist_entry, "_sessions", return_value=ctx):
        await orb_persist_entry._persist_attribution_safe(
            session_id="sid-1", signal_id="sig-1", account_id="A", symbol="HALT",
            intelligence_tier="unranked", consumption_result="DISABLED",
            baseline_quantity=137, actual_quantity=137,
            candidate_snapshot_id=None, candidate_content_digest=None, session=sess,
        )
    params = db.execute.await_args.args[1]
    assert params["baseline_qty"] == 137 and params["actual_qty"] == 137
    assert params["symbol"] == "HALT" and params["consumption_result"] == "DISABLED"
    line = next(r.getMessage() for r in warnings_log
                if r.getMessage().startswith("attribution_event_risk"))
    assert "symbol=HALT" in line and "eligible=False" in line and "mode=LOG_ONLY" in line
    assert "high_importance_in_session=True" in line


async def test_attribution_logging_without_snapshot_does_not_raise(warnings_log):
    sess = _sess(None)
    erl.log_attribution_event_risk(sess, "NVDA", None)
    line = next(r.getMessage() for r in warnings_log
                if r.getMessage().startswith("attribution_event_risk"))
    assert "eligibility_status=unavailable:NOT_FETCHED" in line
