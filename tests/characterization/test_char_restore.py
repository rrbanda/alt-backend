"""Characterization tests for app.orb_restore._restore_session_state_from_db (F9 restart).

Pins what the restore reads (SQL order, one read-only DB session) and exactly what it
writes into ORBSessionState: candidates (Decimal coercion, ETF-floor flag), active
positions per state, session_entries, session_rearm_count, session_stats counters,
realized_pnl, universe source, eligibility exclusions, catalyst vetoes and the regime
playbook, plus the empty / missing / malformed cases. Tests only.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest

from app.config import settings
from app.execution.intents import ORBPosition, ORBPositionState, ORBSessionState
from app.orb_restore import _restore_session_state_from_db
from app.orb_utilities import LEVER_CATALYST_VETO, LEVER_ELIGIBILITY_EXCLUSION
from app.research.alt_orb import BASE_RULES, SessionRules
from tests.characterization._fakes import FakeDB, FakeSessions, patch_sessions

SID = "char-sess-2030-01-02"


def _sess(**over: Any) -> ORBSessionState:
    return ORBSessionState(session_id=SID, session_date=date(2030, 1, 2), **over)


def _db(
    cands: list[dict[str, Any]] | None = None,
    positions: list[dict[str, Any]] | None = None,
    stats: list[dict[str, Any]] | None = None,
    **scalars: Any,
) -> FakeDB:
    return FakeDB(
        rows=[
            ("FROM orb_opening_ranges o", cands or []),
            ("array_remove(array_agg", stats or []),
            ("FROM orb_positions WHERE session_id=:sid", positions or []),
        ],
        scalars=[(f"'{k}'", v) for k, v in scalars.items()],
    )


# The rules the session started with (the worker's own regime check); a restore that
# leaves the playbook alone keeps exactly this object.
START_RULES = SessionRules(entry_cutoff=timedelta(minutes=77),
                           eod_liquidation=timedelta(minutes=7), breakeven_at_r=None)


@contextlib.contextmanager
def _env(db: FakeDB, exclusions: bool = True) -> Iterator[None]:
    with patch_sessions(FakeSessions(db)), \
         patch.object(settings, "ALTOGUARDA_ORB_ELIGIBILITY_EXCLUSIONS", exclusions):
        yield


async def _restore(db: FakeDB, sess: ORBSessionState | None = None, **kw: Any
                   ) -> tuple[ORBSessionState, SessionRules]:
    sess = sess or _sess(rules=START_RULES)
    start = sess.rules
    with _env(db, **kw):
        result = await _restore_session_state_from_db(SID, session=sess)  # type: ignore[func-returns-value]
        assert result is None
    return sess, start


# ── Empty / missing session ───────────────────────────────────────────────────


async def test_empty_session_restores_zero_state_and_reads_in_fixed_order() -> None:
    db = _db()
    sess, start = await _restore(db)
    assert [(c.kind, c.sql.split(" FROM")[0][:40]) for c in db.calls] == [
        ("execute", "SELECT o.symbol, o.asset_id, o.or_open, "),
        ("execute", "SELECT symbol, broker_order_id, state, a"),
        ("execute", "SELECT p.state, p.realized_pnl_usd, p.ac"),
        ("scalar", "SELECT session_stats->>'universe_source'"),
        ("scalar", "SELECT session_stats->'eligibility'"),
        ("scalar", "SELECT session_stats->'catalyst_veto'"),
        ("scalar", "SELECT session_stats->'regime_playbook'"),
    ]
    assert all(c.params == {"sid": SID} for c in db.calls)
    assert len({c.txn for c in db.calls}) == 1 and not db.calls[0].begin  # one read session
    assert "ORDER BY o.rvol_rank" in db.calls[0].sql
    assert "ORDER BY p.closed_at NULLS LAST, p.id" in db.calls[2].sql
    assert "p.state NOT IN ('CANDIDATE')" in db.calls[2].sql

    assert sess.candidates == []
    assert sess.active_positions == {}
    assert sess.session_entries == set()
    assert sess.session_rearm_count == {}
    assert sess.session_stats == {"consecutive_losses": 0}
    assert sess.realized_pnl == Decimal("0")
    assert sess.universe_source == "premarket"
    assert sess.eligibility_excluded == {} and sess.catalyst_vetoed == {}
    assert sess.rules is start


# ── Candidates ────────────────────────────────────────────────────────────────


def _cand_row(sym: str, rank: int, source: str | None = "scan", **over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "symbol": sym, "asset_id": f"asset-{sym.lower()}", "or_open": 19.4, "or_high": "20.00",
        "or_low": Decimal("19.00"), "or_close": 19.9, "or_volume": 123456,
        "liquidity_volume": None, "rvol": 2.5, "rvol_rank": rank, "is_bullish": True,
        "atr14": "1.25", "entry_limit": "20.10", "stop_reference": "19.00",
        "prior_close": 19.5, "universe_source": source,
    }
    row.update(over)
    return row


async def test_candidates_are_restored_in_db_order_with_decimal_coercion() -> None:
    rows = [
        _cand_row("AAAA", 1),
        _cand_row("BBBB", 2, source="etf_floor"),
        _cand_row("CCCC", 3, source=None, prior_close=None, entry_limit=None, atr14=None),
    ]
    sess, _ = await _restore(_db(cands=rows))
    assert [c["symbol"] for c in sess.candidates] == ["AAAA", "BBBB", "CCCC"]
    a = sess.candidates[0]
    assert a == {
        "symbol": "AAAA", "asset_id": "asset-aaaa",
        "or_open": Decimal("19.4"), "or_high": Decimal("20.00"), "or_low": Decimal("19.00"),
        "or_close": Decimal("19.9"), "or_volume": 123456, "liquidity_volume": None,
        "rvol": Decimal("2.5"), "rvol_rank": 1, "is_bullish": True, "atr14": Decimal("1.25"),
        "entry_limit": Decimal("20.10"), "stop_reference": Decimal("19.00"),
        "prior_close": Decimal("19.5"), "is_etf_floor": False,
    }
    assert all(isinstance(a[k], Decimal) for k in ("or_open", "or_high", "rvol", "prior_close"))
    assert isinstance(a["or_volume"], int)
    assert sess.candidates[1]["is_etf_floor"] is True
    c = sess.candidates[2]
    assert c["is_etf_floor"] is False  # NULL source (SQL coalesces) is not etf_floor
    assert (c["prior_close"], c["entry_limit"], c["atr14"]) == (None, None, None)
    assert all("universe_source" not in x for x in sess.candidates)


async def test_candidates_are_appended_to_existing_ones() -> None:
    sess = _sess(candidates=[{"symbol": "ZZZZ"}])
    sess, _ = await _restore(_db(cands=[_cand_row("AAAA", 1)]), sess)
    assert [c["symbol"] for c in sess.candidates] == ["ZZZZ", "AAAA"]


# ── Positions ─────────────────────────────────────────────────────────────────


def _pos_row(pid: str, sym: str, state: str, **over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "symbol": sym, "broker_order_id": None, "state": state, "actual_quantity": None,
        "stop_order_id": None, "id": pid, "actual_avg_entry": None, "actual_stop_price": None,
    }
    row.update(over)
    return row


async def test_positions_in_every_state() -> None:
    rows = [
        _pos_row("p-res", "AAAA", "RESERVED"),
        _pos_row("p-sub", "BBBB", "SUBMITTED", broker_order_id="brk-b"),
        _pos_row("p-rec", "CCCC", "RECOVERING", broker_order_id="brk-c"),
        _pos_row("p-pro", "DDDD", "PROTECTED", broker_order_id="brk-d", stop_order_id="stp-d",
                 actual_quantity=150, actual_avg_entry=20.05, actual_stop_price="19.00"),
        _pos_row("p-exi", "EEEE", "EXITING", broker_order_id="brk-e", stop_order_id="stp-e",
                 actual_quantity=80, actual_avg_entry=Decimal("31.10"), actual_stop_price=0),
        _pos_row("p-clo", "FFFF", "CLOSED", broker_order_id="brk-f", actual_quantity=10),
        _pos_row("p-can", "GGGG", "CANCELED", broker_order_id="brk-g"),
        _pos_row("p-rej", "HHHH", "REJECTED"),
        # a second attempt for AAAA (attempt 0 cancelled, attempt 1 reserved)
        _pos_row("p-can2", "AAAA", "CANCELED"),
    ]
    sess, _ = await _restore(_db(positions=rows))

    assert sess.session_rearm_count == {
        "AAAA": 2, "BBBB": 1, "CCCC": 1, "DDDD": 1, "EEEE": 1, "FFFF": 1, "GGGG": 1, "HHHH": 1}
    # RESERVED never reached the broker: not blocked. AAAA is blocked by its CANCELED row.
    assert sess.session_entries == {"AAAA", "BBBB", "CCCC", "DDDD", "EEEE", "FFFF", "GGGG", "HHHH"}
    assert list(sess.active_positions) == ["p-res", "p-sub", "p-rec", "p-pro", "p-exi"]
    assert sess.active_positions["p-res"] == ORBPosition(
        position_id="p-res", symbol="AAAA", state=ORBPositionState.RESERVED, broker_order_id="",
        stop_order_id="", actual_quantity=0, actual_avg_entry=Decimal("0"),
        actual_stop_price=None, session_id=SID)
    assert sess.active_positions["p-pro"] == ORBPosition(
        position_id="p-pro", symbol="DDDD", state=ORBPositionState.PROTECTED,
        broker_order_id="brk-d", stop_order_id="stp-d", actual_quantity=150,
        actual_avg_entry=Decimal("20.05"), actual_stop_price=Decimal("19.00"), session_id=SID)
    exi = sess.active_positions["p-exi"]
    assert (exi.state, exi.actual_quantity, exi.actual_avg_entry) == (
        ORBPositionState.EXITING, 80, Decimal("31.10"))
    assert exi.actual_stop_price is None  # 0 is falsy -> None
    for p in sess.active_positions.values():
        assert p.eod_exit_attempted is False and p.is_etf_floor is False
        assert p.recovering_since is None
    assert sess.active_positions["p-rec"].state == ORBPositionState.RECOVERING


async def test_reserved_only_symbol_is_not_blocked() -> None:
    sess, _ = await _restore(_db(positions=[_pos_row("p1", "AAAA", "RESERVED")]))
    assert sess.session_entries == set()
    assert sess.session_rearm_count == {"AAAA": 1}
    assert list(sess.active_positions) == ["p1"]


async def test_unknown_position_state_row_is_skipped() -> None:
    """A position row whose state is not an ORBPositionState (e.g. CANDIDATE) is skipped
    with a warning instead of aborting the whole restore."""
    sess, _ = await _restore(_db(positions=[_pos_row("p1", "AAAA", "CANDIDATE"),
                                            _pos_row("p2", "BBBB", "CLOSED")]))
    assert "p1" not in sess.active_positions
    assert "AAAA" not in sess.session_entries and "BBBB" in sess.session_entries


async def test_rearm_counts_add_to_existing_counts() -> None:
    sess = _sess(session_rearm_count={"AAAA": 3}, session_entries={"ZZZZ"})
    sess, _ = await _restore(_db(positions=[_pos_row("p1", "AAAA", "CLOSED")]), sess)
    assert sess.session_rearm_count == {"AAAA": 4}
    assert sess.session_entries == {"ZZZZ", "AAAA"}


# ── session_stats / realized P&L ──────────────────────────────────────────────


def _stat(state: str, pnl: Any = None, qty: Any = None, closed: datetime | None = None,
          sells: list[str] | None = None) -> dict[str, Any]:
    return {"state": state, "realized_pnl_usd": pnl, "actual_quantity": qty, "closed_at": closed,
            "sell_types": sells}


T = [datetime(2030, 1, 2, 15, m, tzinfo=UTC) for m in range(10)]


async def test_session_stats_counters_and_realized_pnl() -> None:
    rows = [
        _stat("RESERVED"),
        _stat("SUBMITTED"),
        _stat("RECOVERING"),
        _stat("PROTECTED", qty=100),
        _stat("EXITING", qty=50),
        _stat("CANCELED"),
        _stat("REJECTED"),
        # closed, never filled: attempted only
        _stat("CLOSED", pnl=Decimal("0"), qty=0, closed=T[0]),
        # closed, filled, no P&L recorded: filled but nothing booked
        _stat("CLOSED", pnl=None, qty=10, closed=T[1]),
        _stat("CLOSED", pnl=Decimal("12.345"), qty=100, closed=T[2], sells=["STOP"]),
        _stat("CLOSED", pnl="-5.00", qty=100, closed=T[3], sells=["STOP", "EXIT"]),
        _stat("CLOSED", pnl=-1.5, qty=30, closed=T[4], sells=["EMERGENCY_EXIT", "STOP"]),
        _stat("CLOSED", pnl=Decimal("2"), qty=20, closed=T[5], sells=["TARGET"]),
        _stat("CLOSED", pnl=Decimal("-3"), qty=20, closed=T[6], sells=None),
    ]
    sess, _ = await _restore(_db(stats=rows))
    assert sess.session_stats == {
        "attempted": 14,
        "filled": 8,  # PROTECTED, EXITING, and the 6 closed rows with shares
        # 1234 (12.345 -> half-even 1234) - 500 - 150 + 200 - 300
        "gross_pnl": 484,
        "stopped": 1,
        "eod": 1,
        "emergency": 1,
        "target_hit": 1,
        "unknown": 1,
        "losses": 3,
        "consecutive_losses": 1,  # ... win (T5), loss (T6)
    }
    assert sess.realized_pnl == Decimal("4.84")


async def test_losing_streak_follows_close_time_not_row_order() -> None:
    rows = [
        _stat("CLOSED", pnl=Decimal("-1"), qty=10, closed=T[3], sells=["STOP"]),
        _stat("CLOSED", pnl=Decimal("-1"), qty=10, closed=T[2], sells=["STOP"]),
        _stat("CLOSED", pnl=Decimal("5"), qty=10, closed=T[1], sells=["STOP"]),
        # closed_at NULL sorts first (epoch)
        _stat("CLOSED", pnl=Decimal("-1"), qty=10, closed=None, sells=["STOP"]),
    ]
    sess, _ = await _restore(_db(stats=rows))
    assert sess.session_stats["consecutive_losses"] == 2
    assert sess.session_stats["losses"] == 3


async def test_stats_add_to_existing_counters_and_pnl_is_rederived() -> None:
    sess = _sess(session_stats={"attempted": 2, "gross_pnl": 1000, "stopped": 1},
                 realized_pnl=Decimal("999"))
    rows = [_stat("CLOSED", pnl=Decimal("-2.50"), qty=10, closed=T[0], sells=["STOP"])]
    sess, _ = await _restore(_db(stats=rows), sess)
    assert sess.session_stats == {"attempted": 3, "gross_pnl": 750, "stopped": 2, "filled": 1,
                                  "losses": 1, "consecutive_losses": 1}
    assert sess.realized_pnl == Decimal("7.5")


# ── universe source ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "source", "in_stats"),
    [
        ("full_universe_rvol", "full_universe_rvol", True),
        ("premarket", "premarket", False),
        ("something_else", "premarket", False),
        (None, "premarket", False),
        (RuntimeError("no column"), "premarket", False),
    ],
)
async def test_universe_source(value: Any, source: str, in_stats: bool) -> None:
    sess, _ = await _restore(_db(universe_source=value))
    assert sess.universe_source == source
    assert ("universe_source" in sess.session_stats) is in_stats
    if in_stats:
        assert sess.session_stats["universe_source"] == source


# ── eligibility exclusions ────────────────────────────────────────────────────

ELIG = {"checked": 12, "excluded": {"AAAA": ["SPLIT", 7], "BBBB": "not-a-list"}}


@pytest.mark.parametrize(
    ("raw", "exclusions", "disabled", "stats", "excluded"),
    [
        (ELIG, True, frozenset(), ELIG, {"AAAA": ["SPLIT", "7"], "BBBB": []}),
        (json.dumps(ELIG), True, frozenset(), ELIG, {"AAAA": ["SPLIT", "7"], "BBBB": []}),
        (ELIG, False, frozenset(), ELIG, {}),
        (ELIG, True, frozenset({LEVER_ELIGIBILITY_EXCLUSION}), ELIG, {}),
        ({"checked": 3, "excluded": ["AAAA"]}, True, frozenset(),
         {"checked": 3, "excluded": ["AAAA"]}, {}),
        (["not", "a", "dict"], True, frozenset(), None, {}),
        (None, True, frozenset(), None, {}),
        ("{not json", True, frozenset(), None, {}),
        (RuntimeError("db"), True, frozenset(), None, {}),
    ],
)
async def test_eligibility_restore(
    raw: Any, exclusions: bool, disabled: frozenset[str], stats: Any, excluded: dict[str, Any]
) -> None:
    sess = _sess(agi_levers_disabled=disabled)
    sess, _ = await _restore(_db(eligibility=raw), sess, exclusions=exclusions)
    assert sess.session_stats.get("eligibility") == stats
    assert ("eligibility" in sess.session_stats) is (stats is not None)
    assert sess.eligibility_excluded == excluded


async def test_eligibility_merges_into_existing_exclusions() -> None:
    sess = _sess(eligibility_excluded={"ZZZZ": ["HALTED"]})
    sess, _ = await _restore(_db(eligibility={"excluded": {"AAAA": ["X"]}}), sess)
    assert sess.eligibility_excluded == {"ZZZZ": ["HALTED"], "AAAA": ["X"]}


# ── catalyst vetoes ───────────────────────────────────────────────────────────

CV = {"polls": 4, "errors": 0, "vetoed": {"AAAA": ["OFFERING_PRICED"], "BBBB": None}}


@pytest.mark.parametrize(
    ("raw", "disabled", "stats", "vetoed"),
    [
        (CV, frozenset(), CV, {"AAAA": ["OFFERING_PRICED"], "BBBB": []}),
        (json.dumps(CV), frozenset(), CV, {"AAAA": ["OFFERING_PRICED"], "BBBB": []}),
        (CV, frozenset({LEVER_CATALYST_VETO}), CV, {}),
        ({"polls": 1, "vetoed": "x"}, frozenset(), {"polls": 1, "vetoed": "x"}, {}),
        (None, frozenset(), None, {}),
        ("[]", frozenset(), None, {}),
        (RuntimeError("db"), frozenset(), None, {}),
    ],
)
async def test_catalyst_veto_restore(
    raw: Any, disabled: frozenset[str], stats: Any, vetoed: dict[str, Any]
) -> None:
    sess, _ = await _restore(_db(catalyst_veto=raw), _sess(agi_levers_disabled=disabled))
    assert sess.session_stats.get("catalyst_veto") == stats
    assert ("catalyst_veto" in sess.session_stats) is (stats is not None)
    assert sess.catalyst_vetoed == vetoed


# ── regime playbook ───────────────────────────────────────────────────────────

PB = {"condition": "vix_stress", "values": {"eod_liquidation_min_before_close": 25}}
PB_RULES = replace(BASE_RULES, eod_liquidation=timedelta(minutes=25))


async def test_playbook_dict_is_reapplied() -> None:
    sess, start = await _restore(_db(regime_playbook=PB))
    assert sess.rules == PB_RULES
    assert sess.session_stats["regime_playbook"] == {
        "condition": "vix_stress", "values": {"eod_liquidation_min_before_close": 25}}


async def test_playbook_json_string_is_reapplied() -> None:
    sess, start = await _restore(_db(regime_playbook=json.dumps(PB)))
    assert sess.rules == PB_RULES
    assert sess.session_stats["regime_playbook"]["condition"] == "vix_stress"


async def test_playbook_whose_values_are_refused_is_stored_as_none() -> None:
    db = _db(regime_playbook={"condition": "vix_stress", "values": {"bogus": 1}})
    sess, _ = await _restore(db)
    assert sess.rules is BASE_RULES  # refused by validation: base rules, not the start rules
    assert "regime_playbook" in sess.session_stats
    assert sess.session_stats["regime_playbook"] is None


async def test_playbook_explicit_null_resets_to_base_rules() -> None:
    sess, start = await _restore(_db(regime_playbook="null"))
    assert sess.rules is BASE_RULES
    assert "regime_playbook" in sess.session_stats
    assert sess.session_stats["regime_playbook"] is None


@pytest.mark.parametrize(
    "raw",
    [None, {"condition": "x", "values": None}, {"condition": "x"}, "[1, 2]",
     RuntimeError("db")],
)
async def test_playbook_absent_or_malformed_is_left_alone(raw: Any) -> None:
    sess, start = await _restore(_db(regime_playbook=raw))
    assert sess.rules is start
    assert "regime_playbook" not in sess.session_stats


async def test_playbook_unparseable_string_is_treated_like_explicit_null() -> None:
    """json.loads fails -> _pb=None while _pb_raw is set: same branch as an explicit null
    (base rules re-applied, stored as None)."""
    sess, start = await _restore(_db(regime_playbook="{oops"))
    assert sess.rules is BASE_RULES
    assert "regime_playbook" in sess.session_stats
    assert sess.session_stats["regime_playbook"] is None


# ── Full session ─────────────────────────────────────────────────────────────


async def test_full_session_restore() -> None:
    db = _db(
        cands=[_cand_row("AAAA", 1), _cand_row("BBBB", 2, source="etf_floor")],
        positions=[
            _pos_row("p-a", "AAAA", "PROTECTED", broker_order_id="brk-a", stop_order_id="stp-a",
                     actual_quantity=100, actual_avg_entry="20.05", actual_stop_price="19.00"),
            _pos_row("p-b", "BBBB", "CLOSED", broker_order_id="brk-b", actual_quantity=40),
        ],
        stats=[
            _stat("PROTECTED", qty=100),
            _stat("CLOSED", pnl=Decimal("-12.00"), qty=40, closed=T[1], sells=["STOP"]),
        ],
        universe_source="full_universe_rvol",
        eligibility={"excluded": {"CCCC": ["EX_DIVIDEND_TODAY"]}},
        catalyst_veto={"vetoed": {"DDDD": ["OFFERING_PRICED"]}},
        regime_playbook=PB,
    )
    sess, start = await _restore(db)
    assert [c["symbol"] for c in sess.candidates] == ["AAAA", "BBBB"]
    assert list(sess.active_positions) == ["p-a"]
    assert sess.session_entries == {"AAAA", "BBBB"}
    assert sess.session_rearm_count == {"AAAA": 1, "BBBB": 1}
    assert sess.session_stats == {
        "attempted": 2, "filled": 2, "gross_pnl": -1200, "stopped": 1, "losses": 1,
        "consecutive_losses": 1, "universe_source": "full_universe_rvol",
        "eligibility": {"excluded": {"CCCC": ["EX_DIVIDEND_TODAY"]}},
        "catalyst_veto": {"vetoed": {"DDDD": ["OFFERING_PRICED"]}},
        "regime_playbook": {"condition": "vix_stress",
                            "values": {"eod_liquidation_min_before_close": 25}},
    }
    assert sess.realized_pnl == Decimal("-12")
    assert sess.universe_source == "full_universe_rvol"
    assert sess.eligibility_excluded == {"CCCC": ["EX_DIVIDEND_TODAY"]}
    assert sess.catalyst_vetoed == {"DDDD": ["OFFERING_PRICED"]}
    assert sess.rules == PB_RULES
    # fields the restore never touches keep their defaults (re-derived elsewhere)
    assert sess.new_entries_open is True and sess.sector_sma_state == {}
    assert sess.intel_tier == {} and sess.cand_snap_id is None
