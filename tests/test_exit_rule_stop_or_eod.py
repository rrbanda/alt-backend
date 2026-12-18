"""Exit rule: no profit target — stop (OTO leg) or EOD flatten only.

RULE_MANIFEST["exit_rule"] == "stop_or_eod" (Zarattini, Barbon & Aziz 2024,
SSRN 4729284: hold to close; edge comes from a few large winners).
"""

from __future__ import annotations

import json
import pathlib
import re
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.execution.intents import ORBPosition, ORBPositionState, ORBSessionState
from app.research import alt_orb


def _db_factory():
    result = MagicMock()
    result.mappings.return_value.all.return_value = []
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=False)
    factory = MagicMock(return_value=ctx)
    factory.begin = MagicMock(return_value=ctx)
    return factory, db


def test_manifest_records_exit_rule_with_rationale():
    value, label, note = alt_orb.RULE_MANIFEST["exit_rule"]
    assert (value, label) == ("stop_or_eod", alt_orb.PUBLISHED_RULE)
    assert "4729284" in note and "OTO" in note
    assert "profit_target_r" not in alt_orb.RULE_MANIFEST
    assert alt_orb.RULE_MANIFEST["eod_liquidation_min_before_close"][0] == 15
    assert alt_orb.config()["rules"]["exit_rule"]["value"] == "stop_or_eod"


def test_no_orb_module_can_submit_a_take_profit():
    """Static guard: no ORB execution path references take-profit submission."""
    root = pathlib.Path(__file__).resolve().parents[1] / "app"
    orb = re.compile(r"take_profit|submit_target\(|TargetIntent|profit_target_r")
    alpaca = re.compile(r"[\"']take_profit[\"']|take_profit_price|order_class.{0,6}bracket")
    offenders = [
        f"{f.name}:{i}"
        for f, pat in [(f, orb) for f in sorted(root.glob("orb_*.py"))]
        + [(root / "execution" / "alpaca.py", alpaca)]
        for i, line in enumerate(f.read_text().splitlines(), 1)
        if pat.search(line) and not line.lstrip().startswith("#")
    ]
    assert offenders == []


@pytest.mark.asyncio
async def test_record_submission_inserts_stop_command_only_and_marks_protected():
    from app.orb_persist_entry import _record_bracket_submission

    sess = ORBSessionState(session_id="s", session_date=date(2026, 12, 16))
    sess.active_positions["pid-1"] = ORBPosition(
        position_id="pid-1", symbol="NVDA", state=ORBPositionState.SUBMITTED
    )
    factory, db = _db_factory()
    with patch("app.orb_persist_entry._sessions", factory), \
         patch("app.orb_entry._cancel_if_unfilled", new=AsyncMock()):
        await _record_bracket_submission(
            position_id="pid-1", sym="NVDA", broker_order_id="parent-1",
            stop_broker_id="stop-leg-1", stop_ref=Decimal("127.00"), qty=8,
            entry_limit=Decimal("130.00"), order_type="limit", is_retest=False,
            executor=AsyncMock(), session=sess,
        )
    sql = [str(c.args[0]) for c in db.execute.call_args_list]
    params = [c.args[1] for c in db.execute.call_args_list]
    inserts = [p for s, p in zip(sql, params, strict=True) if "INSERT INTO orb_commands" in s]
    assert [p["ctype"] for p in inserts] == ["STOP"]
    assert json.loads(inserts[0]["payload"]) == {
        "symbol": "NVDA", "qty": 8, "stop_price": "127.00", "broker_order_id": "stop-leg-1",
    }
    assert any("SET state='PROTECTED'" in s for s in sql)
    assert sess.active_positions["pid-1"].stop_order_id == "stop-leg-1"


@pytest.mark.asyncio
async def test_place_or_restore_stop_never_places_a_target():
    from app.orb_stops import _place_or_restore_stop

    sess = ORBSessionState(session_id="s", session_date=date(2026, 12, 16))
    executor = AsyncMock()
    executor.get_symbol_holding.return_value = 10
    with patch("app.orb_stops._usable_stop_client_id", new=AsyncMock(return_value="cid")), \
         patch("app.orb_stops._submit_stop_and_persist",
               new=AsyncMock(return_value="stop-1")) as submit_stop:
        await _place_or_restore_stop(
            position_id="pid-2", sym="AMD", remaining_shares=10, cum_buy_qty=10,
            avg_entry=Decimal("100.00"),
            pos_row={"state": "PROTECTED", "actual_stop_price": "98.00", "stop_order_id": None},
            active_positions={}, executor=executor, session=sess,
        )
    submit_stop.assert_awaited_once()
    assert submit_stop.await_args.kwargs["actual_stop_price"] == Decimal("98.00")
    executor.submit_target.assert_not_awaited()


def test_backtest_production_preset_has_no_profit_target():
    # The backtest package is a repository tool, not shipped in the runtime image the
    # paper-release signer tests — skip there.
    production = pytest.importorskip("backtest.config").production

    assert production().params.profit_target_r is None
