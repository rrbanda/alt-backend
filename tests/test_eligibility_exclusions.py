"""alt-agi EligibilityAssessment as hard exclusions at the universe freeze.

Fixtures mirror alt-agi build_eligibility() (alt_agi/pipeline/event_risk.py): reason
codes HALTED, SPLIT_WITHIN_2_SESSIONS, ILLIQUID, PRICE_BELOW_MIN (blocking) and
RESUMED_TODAY_AFTER_HALT, EX_DIVIDEND_TODAY, HALT_STATUS_UNKNOWN,
CORPORATE_ACTIONS_UNKNOWN, LIQUIDITY_UNKNOWN (informational).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app import orb_session
from app.config import settings
from app.execution.intents import AccountState, ORBSessionState
from app.orb_full_universe import FullUniverse, select_full_universe
from app.research import alt_orb
from app.services.intelligence_consumer import (
    DEFAULT_ELIGIBILITY_HARD_REASONS,
    EligibilityFetch,
    IntelligenceConsumer,
    build_consumer_from_settings,
    eligibility_exclusions,
    parse_hard_reasons,
)

D = date(2026, 12, 16)
SD = D.isoformat()


@pytest.fixture(autouse=True)
def _enforce_exclusions(monkeypatch):
    """These tests cover the opt-in enforcing mode; the default is log-only (OFF)."""
    monkeypatch.setattr(settings, "ALTOGUARDA_ORB_ELIGIBILITY_EXCLUSIONS", True)


def _sym(symbol: str, eligible: bool, reasons: list[str]) -> dict[str, Any]:
    return {
        "symbol": symbol, "eligible": eligible, "reasons": reasons,
        "halt_status": "HALTED" if "HALTED" in reasons else "NOT_HALTED",
        "corporate_actions": [], "split_within_2_sessions": "SPLIT_WITHIN_2_SESSIONS" in reasons,
        "liquidity_tier": "ILLIQUID" if "ILLIQUID" in reasons else "TIER_1",
        "avg_dollar_volume": 1e9, "price": 50.0, "data_complete": True,
    }


SYMBOLS = [
    _sym("NVDA", True, []),
    _sym("HALT", False, ["HALTED"]),
    _sym("SPLT", False, ["SPLIT_WITHIN_2_SESSIONS", "EX_DIVIDEND_TODAY"]),
    _sym("THIN", False, ["ILLIQUID"]),
    _sym("PENNY", False, ["PRICE_BELOW_MIN"]),  # blocking upstream, not in default hard set
    _sym("RSMD", True, ["RESUMED_TODAY_AFTER_HALT"]),
    _sym("UNKN", True, ["HALT_STATUS_UNKNOWN", "LIQUIDITY_UNKNOWN"]),
]


def _record(
    *, iid: str = f"eligibility-{SD}", model_id: str = "deterministic", status: str = "COMPLETE",
    session_date: str = SD, typed_session_date: str | None = None,
    symbols: Any = None, supersedes_id: str | None = None,
    valid_until: str | None = None, source_type: str = "PUBLIC_OBSERVATION",
) -> dict[str, Any]:
    return {
        "intelligence_id": iid,
        "supersedes_id": supersedes_id,
        "model_id": model_id,
        "status": status,
        "skill_name": "eligibility",
        "typed_output_type": "EligibilityAssessment",
        "valid_until": valid_until or (datetime.now(UTC) + timedelta(hours=6)).isoformat(),
        "context": {"strategy_id": "__market__", "environment": "public",
                    "session_date": session_date, "source_type": source_type},
        "typed_output": {
            "session_date": typed_session_date or session_date,
            "generated_at": datetime.now(UTC).isoformat(),
            "symbols": SYMBOLS if symbols is None else symbols,
            "eligible_count": 3, "ineligible_count": 4, "sources": [],
            "policy_version": "eligibility-v1",
        },
        "limitations": [],
    }


def _consumer(items: list[dict[str, Any]] | Exception) -> IntelligenceConsumer:
    c = IntelligenceConsumer("http://agi:8090", "tok", mode="active_paper")
    c._get = AsyncMock(side_effect=items) if isinstance(items, Exception) else AsyncMock(
        return_value={"items": items})
    return c


# ── consumer: fetch_eligibility ─────────────────────────────────────────────


async def test_fetch_ok_returns_symbol_map_and_queries_session_record():
    c = _consumer([_record()])
    res = await c.fetch_eligibility(SD)
    assert res.ok and res.status == "OK" and res.intelligence_id == f"eligibility-{SD}"
    assert res.symbols == {s["symbol"]: (s["eligible"], s["reasons"]) for s in SYMBOLS}
    path, params = c._get.await_args.args
    assert path == "/v1/intelligence"
    assert params["typed_output_type"] == "EligibilityAssessment"
    assert params["session_date"] == SD
    assert params["exclude_superseded"] == "false" and params["exclude_fixtures"] == "true"


async def test_fetch_typed_output_as_json_string():
    import json

    rec = _record()
    rec["typed_output"] = json.dumps(rec["typed_output"])
    res = await _consumer([rec]).fetch_eligibility(SD)
    assert res.ok and "HALT" in res.symbols


@pytest.mark.parametrize("items,status", [
    ([], "MISSING"),
    ([_record(session_date="2026-12-15")], "STALE"),
    ([_record(typed_session_date="2026-12-15")], "STALE"),
    ([_record(valid_until=(datetime.now(UTC) - timedelta(minutes=1)).isoformat())], "STALE"),
    ([_record(model_id="hermes-agent")], "NON_DETERMINISTIC"),
    ([_record(model_id="")], "NON_DETERMINISTIC"),
    ([_record(status="FAILED")], "UNAVAILABLE"),
    ([_record(symbols="NVDA,HALT")], "MALFORMED"),
    ([_record(symbols=[{"symbol": "HALT", "eligible": "false", "reasons": ["HALTED"]}])],
     "MALFORMED"),
    ([_record(symbols=[{"symbol": "HALT", "eligible": False, "reasons": "HALTED"}])],
     "MALFORMED"),
    ([_record(symbols=[*SYMBOLS, "junk"])], "MALFORMED"),  # one bad row rejects the record
])
async def test_fetch_fail_open_statuses(items, status):
    res = await _consumer(items).fetch_eligibility(SD)
    assert not res.ok and res.symbols is None
    assert res.status == status


async def test_fetch_http_error_is_unavailable():
    res = await _consumer(RuntimeError("503")).fetch_eligibility(SD)
    assert res.status == "UNAVAILABLE" and res.symbols is None


async def test_fetch_not_configured_without_url():
    with patch.object(settings, "ALT_AGI_API_URL", ""), \
         patch.object(settings, "ALT_AGI_CONSUMER_MODE", "disabled"):
        c = build_consumer_from_settings()
    c._get = AsyncMock()
    res = await c.fetch_eligibility(SD)
    assert res.status == "NOT_CONFIGURED"
    c._get.assert_not_called()


async def test_fetch_works_in_disabled_consumer_mode_when_url_set():
    """Eligibility is gated by its own flag, not the ranking consumer mode."""
    with patch.object(settings, "ALT_AGI_API_URL", "http://agi:8090"), \
         patch.object(settings, "ALT_AGI_CONSUMER_MODE", "disabled"):
        c = build_consumer_from_settings()
    c._get = AsyncMock(return_value={"items": [_record()]})
    assert (await c.fetch_eligibility(SD)).ok


async def test_fetch_ignores_newer_agent_record_and_uses_deterministic():
    agent = _record(iid="elig-agent", model_id="hermes-agent", supersedes_id=f"eligibility-{SD}",
                    symbols=[_sym("NVDA", False, ["HALTED"])])
    res = await _consumer([agent, _record()]).fetch_eligibility(SD)
    assert res.ok and res.intelligence_id == f"eligibility-{SD}"
    assert res.symbols["NVDA"] == (True, [])


async def test_fetch_skips_deterministic_record_superseded_by_newer_deterministic():
    newer = _record(iid=f"eligibility-{SD}-r1", supersedes_id=f"eligibility-{SD}",
                    symbols=[_sym("NEWX", False, ["HALTED"])])
    res = await _consumer([newer, _record()]).fetch_eligibility(SD)
    assert res.intelligence_id == f"eligibility-{SD}-r1"
    assert set(res.symbols) == {"NEWX"}


async def test_fetch_accepts_insufficient_data_record():
    res = await _consumer([_record(status="INSUFFICIENT_DATA")]).fetch_eligibility(SD)
    assert res.ok and res.record_status == "INSUFFICIENT_DATA"


# ── pure exclusion rule ─────────────────────────────────────────────────────


def test_exclusions_exact_symbols_with_default_reasons():
    symbols = {s["symbol"]: (s["eligible"], s["reasons"]) for s in SYMBOLS}
    out = eligibility_exclusions(symbols, DEFAULT_ELIGIBILITY_HARD_REASONS)
    assert out == {
        "HALT": ["HALTED"],
        "SPLT": ["SPLIT_WITHIN_2_SESSIONS", "EX_DIVIDEND_TODAY"],
        "THIN": ["ILLIQUID"],
    }  # PENNY (PRICE_BELOW_MIN), RSMD, UNKN, NVDA kept


def test_exclusions_require_eligible_false():
    assert eligibility_exclusions({"X": (True, ["HALTED"])}, {"HALTED"}) == {}
    assert eligibility_exclusions(None, {"HALTED"}) == {}


def test_parse_hard_reasons():
    assert parse_hard_reasons("halted, PRICE_BELOW_MIN ,") == {"HALTED", "PRICE_BELOW_MIN"}
    assert parse_hard_reasons("") == DEFAULT_ELIGIBILITY_HARD_REASONS
    assert parse_hard_reasons(None) == DEFAULT_ELIGIBILITY_HARD_REASONS
    from app.config import Settings

    assert Settings.model_fields["ALTOGUARDA_ORB_ELIGIBILITY_EXCLUSIONS"].default is False
    assert parse_hard_reasons(settings.ALTOGUARDA_ORB_ELIGIBILITY_HARD_REASONS) == {
        "HALTED", "SPLIT_WITHIN_2_SESSIONS", "ILLIQUID"}


def test_manifest_documents_eligibility_rule():
    value, prov, note = alt_orb.RULE_MANIFEST["eligibility_hard_exclusions"]
    assert prov == alt_orb.ALT_ADAPTATION
    assert set(value.split(",")) == DEFAULT_ELIGIBILITY_HARD_REASONS
    assert "fail open" in note
    # exclusions run before the stream cap / top-20 RVOL cut, so a slot can be backfilled
    assert "never adds" not in note and "next-ranked" in note
    # coverage: only premarket-scan symbols are assessed; the rest fail open
    assert "premarket-scan symbols" in note and "unassessed" in note
    # halts can lift on a newer record; split / illiquid are sticky
    assert "HALTED" in note and "sticky" in note
    assert "eligibility_hard_exclusions" in alt_orb.config()["rules"]


# ── 09:25 universe freeze ───────────────────────────────────────────────────


class _FakeConsumer:
    def __init__(self, result: EligibilityFetch | Exception | None = None, delay: float = 0):
        self.result = result
        self.delay = delay
        self.calls: list[str] = []

    async def fetch_eligibility(self, session_date: str) -> EligibilityFetch:
        self.calls.append(session_date)
        if self.delay:
            await asyncio.sleep(self.delay)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result  # type: ignore[return-value]


def _u(sym: str) -> dict[str, Any]:
    return {"symbol": sym, "asset_id": f"id-{sym}", "atr14": Decimal("1"), "adv20": Decimal("1e8"),
            "prior_close": Decimal("50"), "rank": 1, "from_scan": True}


UNIVERSE_SYMS = ["NVDA", "HALT", "SPLT", "THIN", "PENNY", "RSMD", "AAPL"]


def _ok_fetch() -> EligibilityFetch:
    return EligibilityFetch(
        status="OK", intelligence_id=f"eligibility-{SD}", record_status="COMPLETE",
        symbols={s["symbol"]: (s["eligible"], s["reasons"]) for s in SYMBOLS},
    )


async def _build(monkeypatch, consumer) -> tuple[ORBSessionState, list[str]]:
    sess = ORBSessionState(session_id="sid-1", session_date=D)
    sess.intel_consumer = consumer
    monkeypatch.setattr(settings, "ALTOGUARDA_ORB_FULL_UNIVERSE_RVOL", False)
    monkeypatch.setattr(orb_session, "_fetch_premarket_scan_symbols",
                        AsyncMock(return_value=[{"symbol": s} for s in UNIVERSE_SYMS]))
    monkeypatch.setattr(orb_session, "build_universe_from_premarket_scan",
                        AsyncMock(return_value=[_u(s) for s in UNIVERSE_SYMS]))

    async def _refreeze(_d, _e, _f, prov, prov_scan):
        return prov, prov_scan

    monkeypatch.setattr(orb_session, "_refreeze_universe_from_latest_scan", _refreeze)
    monkeypatch.setattr(orb_session, "_add_etf_floor_to_universe", AsyncMock())
    monkeypatch.setattr(orb_session, "attach_iex_volume_share", AsyncMock())

    async def _baseline(symbols, *_a, **_k):
        return {s: [1000] * 14 for s in symbols}

    monkeypatch.setattr(orb_session, "fetch_or_baseline", _baseline)
    persist = AsyncMock()
    monkeypatch.setattr(orb_session, "_persist_session_and_scan", persist)
    monkeypatch.setattr(orb_session, "_persist_eligibility_stats", AsyncMock())
    result = await orb_session._build_fresh_universe(D, object(), session=sess)
    assert result is not None
    universe, _swb, _bl = result
    # what is persisted to orb_universe is exactly the filtered universe
    assert [u["symbol"] for u in persist.await_args.args[1]] == [u["symbol"] for u in universe]
    return sess, [u["symbol"] for u in universe]


@pytest.fixture
def session_log():
    """Capture app.orb_session WARNING+ messages with a handler on that logger itself.

    pytest's log capture relies on propagation to the root logger, which the app's
    logging setup (configured by other test modules) can disable — making log
    assertions depend on test order. A handler on the logger is order-independent.
    """
    import logging

    lg = logging.getLogger("app.orb_session")
    records: list[str] = []

    class _ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    handler = _ListHandler(level=logging.WARNING)
    prev_disabled, prev_level = lg.disabled, lg.level
    lg.disabled = False
    lg.setLevel(logging.WARNING)
    lg.addHandler(handler)
    try:
        yield records
    finally:
        lg.removeHandler(handler)
        lg.disabled, lg.level = prev_disabled, prev_level


async def test_freeze_drops_exactly_hard_excluded_symbols(monkeypatch, session_log):
    sess, syms = await _build(monkeypatch, _FakeConsumer(_ok_fetch()))
    assert syms == ["NVDA", "PENNY", "RSMD", "AAPL"]
    assert sess.eligibility_excluded == {
        "HALT": ["HALTED"],
        "SPLT": ["SPLIT_WITHIN_2_SESSIONS", "EX_DIVIDEND_TODAY"],
        "THIN": ["ILLIQUID"],
    }
    stats = sess.session_stats["eligibility"]
    assert stats["status"] == "APPLIED" and stats["intelligence_id"] == f"eligibility-{SD}"
    assert set(stats["excluded"]) == {"HALT", "SPLT", "THIN"}
    assert stats["assessed"] == len(SYMBOLS)
    assert any("eligibility_excluded symbol=HALT reasons=HALTED" in m for m in session_log)


async def test_freeze_custom_reason_set_adds_price_below_min(monkeypatch):
    monkeypatch.setattr(settings, "ALTOGUARDA_ORB_ELIGIBILITY_HARD_REASONS",
                        "HALTED,PRICE_BELOW_MIN")
    _sess, syms = await _build(monkeypatch, _FakeConsumer(_ok_fetch()))
    assert syms == ["NVDA", "SPLT", "THIN", "RSMD", "AAPL"]


@pytest.mark.parametrize("result", [
    EligibilityFetch(status="MISSING"),
    EligibilityFetch(status="STALE", limitations=["record session_date='2026-12-15'"]),
    EligibilityFetch(status="MALFORMED", limitations=["symbols is not a list"]),
    EligibilityFetch(status="NON_DETERMINISTIC", intelligence_id="elig-agent"),
    RuntimeError("boom"),
    {"HALT": (False, ["HALTED"])},  # wrong return type from a consumer
])
async def test_freeze_fails_open(monkeypatch, session_log, result):
    sess, syms = await _build(monkeypatch, _FakeConsumer(result))  # type: ignore[arg-type]
    assert syms == UNIVERSE_SYMS
    assert sess.eligibility_excluded == {}
    stats = sess.session_stats["eligibility"]
    assert stats["status"] != "APPLIED" and stats["excluded"] == {}
    assert stats["limitations"] and stats["limitations"][0].startswith("ELIGIBILITY_")
    assert any("eligibility_fail_open stage=freeze_0925" in m for m in session_log)


async def test_freeze_fails_open_on_timeout(monkeypatch):
    monkeypatch.setattr(orb_session, "_ELIGIBILITY_FETCH_TIMEOUT_SECONDS", 0.01)
    sess, syms = await _build(monkeypatch, _FakeConsumer(_ok_fetch(), delay=1.0))
    assert syms == UNIVERSE_SYMS
    assert sess.session_stats["eligibility"]["status"] == "UNAVAILABLE"


async def test_freeze_fails_open_without_consumer(monkeypatch):
    sess, syms = await _build(monkeypatch, None)
    assert syms == UNIVERSE_SYMS
    assert sess.session_stats["eligibility"]["status"] == "NOT_CONFIGURED"


async def test_flag_off_restores_baseline_behaviour(monkeypatch):
    monkeypatch.setattr(settings, "ALTOGUARDA_ORB_ELIGIBILITY_EXCLUSIONS", False)
    consumer = _FakeConsumer(_ok_fetch())
    sess, syms = await _build(monkeypatch, consumer)
    assert syms == UNIVERSE_SYMS
    assert consumer.calls == []
    assert sess.eligibility_excluded == {} and "eligibility" not in sess.session_stats
    assert await orb_session._load_eligibility_exclusions(D, "recheck_0930", session=sess) == {}
    assert consumer.calls == []


async def test_recheck_accumulates_and_does_not_lift_without_newer_record():
    sess = ORBSessionState(session_id="sid-1", session_date=D)
    sess.intel_consumer = _FakeConsumer(EligibilityFetch(status="MISSING"))
    assert await orb_session._load_eligibility_exclusions(D, "freeze_0925", session=sess) == {}
    # 09:30: record now published → applied
    sess.intel_consumer = _FakeConsumer(EligibilityFetch(
        status="OK", intelligence_id="e1", record_status="COMPLETE",
        symbols={"HALT": (False, ["HALTED"]), "NVDA": (True, [])}))
    new = await orb_session._load_eligibility_exclusions(D, "recheck_0930", session=sess)
    assert new == {"HALT": ["HALTED"]}
    # a record that clears HALT but cannot be proven newer (no recorded_at, no supersedes
    # link) — or a failed fetch — does not lift the exclusion
    sess.intel_consumer = _FakeConsumer(EligibilityFetch(
        status="OK", intelligence_id="e2", record_status="COMPLETE",
        symbols={"HALT": (True, ["RESUMED_TODAY_AFTER_HALT"])}))
    assert await orb_session._load_eligibility_exclusions(D, "late", session=sess) == {}
    sess.intel_consumer = _FakeConsumer(RuntimeError("down"))
    await orb_session._load_eligibility_exclusions(D, "later", session=sess)
    assert sess.eligibility_excluded == {"HALT": ["HALTED"]}
    stats = sess.session_stats["eligibility"]
    assert stats["status"] == "APPLIED" and stats["excluded"] == {"HALT": ["HALTED"]}
    assert any(x.startswith("ELIGIBILITY_MISSING@freeze_0925") for x in stats["limitations"])


async def test_insufficient_data_record_applies_and_records_limitation():
    sess = ORBSessionState(session_id="sid-1", session_date=D)
    sess.intel_consumer = _FakeConsumer(EligibilityFetch(
        status="OK", intelligence_id="e1", record_status="INSUFFICIENT_DATA",
        symbols={"SPLT": (False, ["HALT_STATUS_UNKNOWN", "SPLIT_WITHIN_2_SESSIONS"])}))
    assert await orb_session._load_eligibility_exclusions(D, "freeze_0925", session=sess) == {
        "SPLT": ["HALT_STATUS_UNKNOWN", "SPLIT_WITHIN_2_SESSIONS"]}
    assert any("INSUFFICIENT_DATA" in x for x in sess.session_stats["eligibility"]["limitations"])


async def test_persist_eligibility_stats_merges_jsonb():
    sess = ORBSessionState(session_id="sid-9", session_date=D)
    sess.session_stats["eligibility"] = {"status": "APPLIED", "excluded": {"HALT": ["HALTED"]}}
    db = AsyncMock()

    class _Ctx:
        async def __aenter__(self):
            return db

        async def __aexit__(self, *a):
            return False

    with patch.object(orb_session._sessions, "begin", return_value=_Ctx()):
        await orb_session._persist_eligibility_stats(session=sess)
    sql = str(db.execute.await_args.args[0])
    assert "jsonb_build_object('eligibility'" in sql
    assert db.execute.await_args.args[1]["sid"] == "sid-9"
    assert '"HALT": ["HALTED"]' in db.execute.await_args.args[1]["e"]


# ── full-universe RVOL path ─────────────────────────────────────────────────


class _BarsExec:
    def __init__(self, or_vols: dict[str, int]) -> None:
        self.or_vols = or_vols

    async def get_bars(self, symbols, start, end, timeframe="1Min", feed="iex", limit=50,
                       adjustment=None):
        from datetime import time as _t

        from app.orb_utilities import ET

        def _bars(v):
            return [{"t": datetime.combine(D, _t(9, 30 + i), tzinfo=ET).isoformat(),
                     "o": "10", "h": "10.5", "l": "9.9", "c": "10.4", "v": v} for i in range(5)]
        return {s: _bars(self.or_vols[s]) for s in symbols if s in self.or_vols}


def _fu_item(sym: str) -> dict[str, Any]:
    return {"symbol": sym, "asset_id": f"id-{sym}", "atr14": Decimal("1.00"),
            "adv20": Decimal("1e8"), "prior_close": Decimal("10")}


async def test_full_universe_never_selects_excluded_symbol():
    syms = [f"S{i:02d}" for i in range(25)]
    fu = FullUniverse(D, {s: _fu_item(s) for s in syms}, {s: [1000] * 14 for s in syms})
    vols = {s: (i + 1) * 100 for i, s in enumerate(syms)}  # RVOL 0.5..12.5; S24 highest
    ex = _BarsExec(vols)
    base = await select_full_universe(fu, [], {}, D, ex)
    sel = await select_full_universe(fu, [], {}, D, ex, excluded=frozenset({"S24", "S20"}))
    assert base is not None and sel is not None
    base_syms = [u["symbol"] for u in base.universe]
    sel_syms = [u["symbol"] for u in sel.universe]
    assert "S24" in base_syms and "S20" in base_syms
    assert "S24" not in sel_syms and "S20" not in sel_syms
    assert all(s not in {"S24", "S20"} for s, _ in sel.ranked)
    assert sel.counts["eligibility_excluded"] == 2


# ── entry gate ──────────────────────────────────────────────────────────────


async def test_entry_gate_refuses_eligibility_excluded_symbol():
    from app.orb_risk import KillSwitch, check_entry_allowed

    account = AccountState(id="A", account_number="A", equity=Decimal("100000"),
                           cash=Decimal("100000"), buying_power=Decimal("400000"))
    sess = ORBSessionState(session_id="sid", session_date=date(2026, 12, 15))
    sess.eligibility_excluded = {"HALT": ["HALTED"]}
    with patch("app.orb_risk.read_kill_switch", new_callable=AsyncMock,
               return_value=KillSwitch()):
        assert await check_entry_allowed("HALT", account, sess) == "ELIGIBILITY_EXCLUDED"
        assert await check_entry_allowed("NVDA", account, sess) is None


# ── F9 restart ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("flag", [True, False])
async def test_restore_keeps_eligibility_exclusions(monkeypatch, flag):
    from unittest.mock import MagicMock

    from app.orb_restore import _restore_session_state_from_db

    monkeypatch.setattr(settings, "ALTOGUARDA_ORB_ELIGIBILITY_EXCLUSIONS", flag)
    rows = MagicMock(mappings=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[]))))
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[rows, rows, rows])
    elig = {"status": "APPLIED", "excluded": {"HALT": ["HALTED"]}}

    async def _scalar(stmt, _params=None):
        return elig if "'eligibility'" in str(stmt) else None

    db.scalar = _scalar
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    sess = ORBSessionState(session_id="sid", session_date=D)
    with patch("app.orb_restore._sessions", return_value=ctx):
        await _restore_session_state_from_db("sid", session=sess)
    assert sess.session_stats["eligibility"] == elig
    assert sess.eligibility_excluded == ({"HALT": ["HALTED"]} if flag else {})


async def test_persist_eligibility_stats_times_out_and_continues(monkeypatch, session_log):
    """A hung orb_sessions UPDATE must not stall the 09:30 critical path."""
    sess = ORBSessionState(session_id="sid-9", session_date=D)
    sess.session_stats["eligibility"] = {"status": "APPLIED", "excluded": {"HALT": ["HALTED"]}}
    monkeypatch.setattr(orb_session, "_ELIGIBILITY_PERSIST_TIMEOUT_SECONDS", 0.05)

    class _Hang:
        async def __aenter__(self):
            await asyncio.sleep(30)

        async def __aexit__(self, *a):
            return False

    loop = asyncio.get_running_loop()
    t0 = loop.time()
    with patch.object(orb_session._sessions, "begin", return_value=_Hang()):
        await orb_session._persist_eligibility_stats(session=sess)
    assert loop.time() - t0 < 2.0
    assert any("eligibility_stats_persist_timeout" in m and "timeout=0.05" in m
               for m in session_log)


# ── lifting HALTED exclusions on a newer record ─────────────────────────────

T1 = "2026-12-16T14:20:00+00:00"
T2 = "2026-12-16T14:29:00+00:00"


def _elig(iid: str, recorded_at: str | None, symbols: dict[str, tuple[bool, list[str]]],
          halt: dict[str, str] | None = None, supersedes_id: str | None = None,
          record_status: str = "COMPLETE",
          ) -> EligibilityFetch:
    # Default halt_status mirrors alt-agi COMPLETE records: every row carries one.
    if halt is None:
        halt = {s: ("HALTED" if "HALTED" in r else "NOT_HALTED") for s, (_e, r) in symbols.items()}
    return EligibilityFetch(status="OK", intelligence_id=iid, record_status=record_status,
                            symbols=symbols, recorded_at=recorded_at,
                            supersedes_id=supersedes_id, halt_status=halt)


FIRST = {"HALT": (False, ["HALTED"]), "SPLT": (False, ["SPLIT_WITHIN_2_SESSIONS"]),
         "THIN": (False, ["ILLIQUID"]), "HALT2": (False, ["HALTED"])}
ALL_CLEAR = {s: (True, []) for s in FIRST}


async def _first(sess: ORBSessionState) -> None:
    sess.intel_consumer = _FakeConsumer(_elig("e1", T1, FIRST, {"HALT": "HALTED",
                                                                "HALT2": "HALTED"}))
    await orb_session._load_eligibility_exclusions(D, "freeze_0925", session=sess)
    assert set(sess.eligibility_excluded) == {"HALT", "SPLT", "THIN", "HALT2"}


async def test_fetch_exposes_recorded_at_supersedes_and_halt_status():
    rec = _record(iid="e2", supersedes_id="e1")
    rec["recorded_at"] = T2
    res = await _consumer([rec]).fetch_eligibility(SD)
    assert res.recorded_at == T2 and res.supersedes_id == "e1"
    assert res.halt_status["HALT"] == "HALTED" and res.halt_status["NVDA"] == "NOT_HALTED"


async def test_newer_record_lifts_only_halted_split_and_illiquid_stay_sticky(session_log):
    sess = ORBSessionState(session_id="sid-1", session_date=D)
    await _first(sess)
    sess.intel_consumer = _FakeConsumer(_elig("e2", T2, ALL_CLEAR))
    await orb_session._load_eligibility_exclusions(D, "recheck_0930", session=sess)
    assert sess.eligibility_excluded == {"SPLT": ["SPLIT_WITHIN_2_SESSIONS"],
                                         "THIN": ["ILLIQUID"]}
    stats = sess.session_stats["eligibility"]
    assert set(stats["excluded"]) == {"SPLT", "THIN"}
    assert stats["lifted"]["HALT"] == {
        "reason": "ELIGIBLE", "stage": "recheck_0930", "intelligence_id": "e2",
        "previous_reasons": ["HALTED"]}
    assert set(stats["lifted"]) == {"HALT", "HALT2"}
    assert stats["intelligence_id"] == "e2" and stats["recorded_at"] == T2
    assert any("eligibility_lifted symbol=HALT reason=ELIGIBLE" in m for m in session_log)


async def test_newer_record_lifts_on_halt_resumed_via_supersedes():
    sess = ORBSessionState(session_id="sid-1", session_date=D)
    await _first(sess)
    # no recorded_at, but e2 supersedes e1; HALT eligible=false only for a non-hard code
    sess.intel_consumer = _FakeConsumer(_elig(
        "e2", None, {"HALT": (False, ["PRICE_BELOW_MIN"]), "HALT2": (False, ["HALTED"])},
        {"HALT": "RESUMED_TODAY", "HALT2": "HALTED"}, supersedes_id="e1"))
    await orb_session._load_eligibility_exclusions(D, "recheck_0930", session=sess)
    assert "HALT" not in sess.eligibility_excluded
    assert sess.session_stats["eligibility"]["lifted"]["HALT"]["reason"] == "HALT_RESUMED"
    assert sess.eligibility_excluded["HALT2"] == ["HALTED"]


@pytest.mark.parametrize("res", [
    _elig("e1", T1, ALL_CLEAR),                        # same record re-read
    _elig("e0", "2026-12-16T14:10:00+00:00", ALL_CLEAR),  # older record
    _elig("e2", None, ALL_CLEAR),                      # ordering unknown
    _elig("e2", T2, {"HALT": (False, ["HALTED", "ILLIQUID"])}, {"HALT": "RESUMED_TODAY"}),
    _elig("e2", T2, {"NVDA": (True, [])}),             # symbol not assessed
])
async def test_no_lift_without_newer_clean_assessment(res):
    sess = ORBSessionState(session_id="sid-1", session_date=D)
    await _first(sess)
    sess.intel_consumer = _FakeConsumer(res)
    await orb_session._load_eligibility_exclusions(D, "recheck_0930", session=sess)
    assert "HALT" in sess.eligibility_excluded
    assert "HALT" not in sess.session_stats["eligibility"].get("lifted", {})


async def test_lifted_symbol_not_reexcluded_by_older_record():
    sess = ORBSessionState(session_id="sid-1", session_date=D)
    await _first(sess)
    sess.intel_consumer = _FakeConsumer(_elig("e2", T2, ALL_CLEAR))
    await orb_session._load_eligibility_exclusions(D, "recheck_0930", session=sess)
    sess.intel_consumer = _FakeConsumer(_elig("e1", T1, FIRST))  # stale read-back
    assert await orb_session._load_eligibility_exclusions(D, "late", session=sess) == {}
    assert "HALT" not in sess.eligibility_excluded


async def test_after_candidate_freeze_lift_only_clears_candidates():
    sess = ORBSessionState(session_id="sid-1", session_date=D)
    await _first(sess)
    sess.candidates = [{"symbol": "HALT"}, {"symbol": "NVDA"}]
    sess.intel_consumer = _FakeConsumer(_elig("e2", T2, ALL_CLEAR))
    await orb_session._load_eligibility_exclusions(
        D, "post_freeze", session=sess, after_candidate_freeze=True)
    assert "HALT" not in sess.eligibility_excluded
    assert sess.eligibility_excluded["HALT2"] == ["HALTED"]  # not a candidate → stays


async def test_dropped_symbol_stays_out_of_full_universe_after_lift(monkeypatch):
    """A symbol removed from the universe list at 09:25 is never re-added, even if lifted."""
    sess, syms = await _build(monkeypatch, _FakeConsumer(_elig(
        "e1", T1, {"HALT": (False, ["HALTED"]), "NVDA": (True, [])})))
    assert "HALT" not in syms and sess.eligibility_dropped == {"HALT"}
    sess.intel_consumer = _FakeConsumer(_elig("e2", T2, {"HALT": (True, [])}))
    await orb_session._load_eligibility_exclusions(D, "recheck_0930", session=sess)
    assert "HALT" not in sess.eligibility_excluded
    assert sess.session_stats["eligibility"]["lifted"]["HALT"]["universe_dropped"] is True

    async def _done():
        return FullUniverse(D, {}, {})

    sess.full_universe_task = asyncio.ensure_future(_done())
    await sess.full_universe_task
    sel = AsyncMock(return_value=None)
    monkeypatch.setattr(orb_session, "select_full_universe", sel)
    await orb_session._apply_full_universe_selection(D, object(), None, [], [], {}, session=sess)
    assert "HALT" in sel.await_args.kwargs["excluded"]


async def test_post_freeze_recheck_loop_lifts_and_persists(monkeypatch):
    sess = ORBSessionState(session_id="sid-1", session_date=D)
    await _first(sess)
    sess.candidates = [{"symbol": "HALT"}]
    sess.intel_consumer = _FakeConsumer(_elig("e2", T2, ALL_CLEAR))
    monkeypatch.setattr(orb_session, "_ELIGIBILITY_POST_FREEZE_INTERVAL_SECONDS", 0.01)
    persist = AsyncMock()
    monkeypatch.setattr(orb_session, "_persist_eligibility_stats", persist)
    task = asyncio.create_task(orb_session._eligibility_post_freeze_loop(D, session=sess))
    for _ in range(100):
        await asyncio.sleep(0.01)
        if "HALT" not in sess.eligibility_excluded:
            break
    sess.new_entries_open = False
    await asyncio.wait_for(task, 1)
    assert "HALT" not in sess.eligibility_excluded
    assert sess.session_stats["eligibility"]["lifted"]["HALT"]["stage"] == "post_freeze"
    assert persist.await_count >= 1


# ── review fixes: lifts need positive evidence; bounded limitations; typo'd codes ──


@pytest.mark.parametrize("res", [
    # halts feed down upstream: INSUFFICIENT_DATA record, eligible=true, halt UNKNOWN
    _elig("e2", T2, ALL_CLEAR, {s: "UNKNOWN" for s in FIRST}, record_status="INSUFFICIENT_DATA"),
    # COMPLETE but halt_status UNKNOWN / missing → last known status (HALTED) stands
    _elig("e2", T2, ALL_CLEAR, {s: "UNKNOWN" for s in FIRST}),
    _elig("e2", T2, ALL_CLEAR, {"NVDA": "NOT_HALTED"}),
    # positive status but on an INSUFFICIENT_DATA record
    _elig("e2", T2, ALL_CLEAR, {s: "NOT_HALTED" for s in FIRST},
          record_status="INSUFFICIENT_DATA"),
])
async def test_halted_not_lifted_without_positive_evidence(res):
    sess = ORBSessionState(session_id="sid-1", session_date=D)
    await _first(sess)
    sess.intel_consumer = _FakeConsumer(res)
    await orb_session._load_eligibility_exclusions(D, "recheck_0930", session=sess)
    assert sess.eligibility_excluded["HALT"] == ["HALTED"]
    assert sess.eligibility_excluded["HALT2"] == ["HALTED"]
    assert not sess.session_stats["eligibility"].get("lifted")


def test_limitations_are_deduplicated_and_capped():
    stats: dict = {}
    for _ in range(5):
        orb_session._append_limitation(stats, "same")
    assert stats["limitations"] == ["same"]
    for i in range(200):
        orb_session._append_limitation(stats, f"x{i}")
    assert len(stats["limitations"]) == orb_session._ELIGIBILITY_MAX_LIMITATIONS + 1
    assert stats["limitations"][-1] == "…truncated"


def test_unknown_hard_reason_codes_are_dropped_not_silently_disabling(monkeypatch):
    from unittest.mock import MagicMock

    import app.services.intelligence_consumer as ic

    # Patch the module logger: caplog depends on global logging config, which other
    # tests (structlog setup) change in the full suite.
    log = MagicMock()
    monkeypatch.setattr(ic, "logger", log)
    assert ic.parse_hard_reasons("HALTD") == ic.DEFAULT_ELIGIBILITY_HARD_REASONS  # → defaults
    assert ic.parse_hard_reasons("halted, ILIQUID") == frozenset({"HALTED"})      # dropped
    assert log.warning.call_count == 2
    assert "eligibility_hard_reasons_unknown" in log.warning.call_args.args[0]


async def test_restore_branch_starts_eligibility_recheck(monkeypatch):
    from app import orb_restore

    started: list = []

    class _Reached(Exception):
        pass

    def _start(d, session=None):
        started.append((d, session))
        raise _Reached  # stop before the stream/DB part of the restore branch

    monkeypatch.setattr(orb_session, "start_eligibility_recheck", _start)
    sess = ORBSessionState(session_id="sid-1", session_date=D)

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(orb_restore, "_restore_session_state_from_db", _noop)
    monkeypatch.setattr(orb_restore, "_restore_snap_id_and_intel", _noop)
    import app.orb_universe as ou
    monkeypatch.setattr(ou, "fetch_sector_sma_state", lambda *a, **k: _noop())
    close = datetime(2026, 12, 16, 21, 0, tzinfo=UTC)
    with pytest.raises(_Reached):
        await orb_restore._session_restore_branch(D, object(), close, "sid-1", session=sess)
    assert started == [(D, sess)]

