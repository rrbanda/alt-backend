"""#desk session events (app/desk_events.py, alt-agi spec 0001 K2): every event the worker
emits validates against the published schema, delivery never raises or blocks, and the
order-path hooks emit after their state change."""

from __future__ import annotations

import asyncio
import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import jsonschema
import pytest

from app import desk_events
from app.desk_events import envelope, post

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = json.loads((ROOT / "contracts" / "desk-events.schema.json").read_text())
D = date(2026, 12, 21)

SAMPLES: dict[str, dict[str, Any]] = {
    "session.start": {"feed": "iex", "agi_levers_disabled": []},
    "session.go_nogo": {"go": True, "candidates": ["NVDA", "SPY"], "universe": 22,
                        "entries_open": True},
    "entry.filled": {"position_id": "p1", "symbol": "NVDA", "quantity": 36,
                     "avg_entry": Decimal("181.20"), "stop": Decimal("178.40")},
    "exit.filled": {"position_id": "p1", "symbol": "NVDA", "quantity": 36,
                    "avg_entry": Decimal("181.20"), "realized_pnl": Decimal("168.71"),
                    "r_multiple": Decimal("1.67"), "outcome": "CLOSED"},
    "session.halt": {"kind": "flatten", "reason": "KILL_SWITCH_FLATTEN",
                     "realized_pnl": Decimal("-12.5"), "unrealized_pnl": Decimal("0")},
    "session.eod": {"realized_pnl": Decimal("83.10"), "attempted": 9, "rejected": 0,
                    "halt_reason": None, "refusals": {"CANDLE_CLOSE_REJECTED": 4}},
}


def test_schema_covers_exactly_the_emitted_types() -> None:
    assert set(SCHEMA["properties"]["type"]["enum"]) == set(desk_events.EVENT_TYPES) == set(SAMPLES)


@pytest.mark.parametrize("event_type", sorted(SAMPLES))
def test_every_event_validates(event_type: str) -> None:
    body = envelope(event_type, D, SAMPLES[event_type])
    jsonschema.validate(body, SCHEMA)
    json.dumps(body)
    assert body["data"] and "account" not in json.dumps(body).lower()


def test_schema_rejects_a_malformed_event() -> None:
    bad = envelope("exit.filled", D, {"symbol": "X"})
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(bad, SCHEMA)


def test_unknown_type_is_refused() -> None:
    with pytest.raises(ValueError):
        envelope("trade.advice", D, {})


def test_disabled_feed_is_a_no_op(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(desk_events.settings, "ALTOGUARDA_DESK_EVENTS_URL", "", raising=False)
    assert asyncio.run(post("session.start", D, SAMPLES["session.start"])) is False
    desk_events.emit("session.start", D, **SAMPLES["session.start"])  # no loop, no raise


class _Client:
    def __init__(self, sent: list[Any], fail: bool) -> None:
        self.sent, self.fail = sent, fail

    async def __aenter__(self) -> _Client:
        return self

    async def __aexit__(self, *a: object) -> None:
        return None

    async def post(self, url: str, json: Any) -> httpx.Response:
        if self.fail:
            raise httpx.ConnectError("down")
        self.sent.append((url, json))
        return httpx.Response(204, request=httpx.Request("POST", url))


def test_emit_delivers_in_the_background_and_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[Any] = []
    monkeypatch.setattr(desk_events.settings, "ALTOGUARDA_DESK_EVENTS_URL", "http://bridge/x",
                        raising=False)

    async def run(fail: bool) -> None:
        with patch.object(desk_events.httpx, "AsyncClient", lambda **kw: _Client(sent, fail)):
            desk_events.emit("session.go_nogo", D, **SAMPLES["session.go_nogo"])
            await asyncio.gather(*desk_events._background)

    asyncio.run(run(False))
    assert sent and sent[0][1]["type"] == "session.go_nogo"
    jsonschema.validate(sent[0][1], SCHEMA)
    asyncio.run(run(True))   # a dead feed is logged, not raised
    assert len(sent) == 1


def test_exit_event_reports_r_on_risk_taken(monkeypatch: pytest.MonkeyPatch) -> None:
    from app import orb_fills
    got: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(desk_events, "emit", lambda t, d=None, **kw: got.append((t, kw)))
    orb_fills._emit_exit("p1", "NVDA", 36, Decimal("181.20"), Decimal("50.40"),
                         {"planned_stop_price": Decimal("178.40")})
    t, data = got[0]
    assert t == "exit.filled" and data["r_multiple"] == Decimal("0.50")   # 50.40 / (2.80*36)
    jsonschema.validate(envelope(t, D, data), SCHEMA)
    orb_fills._emit_exit("p2", "KMX", 0, Decimal("0"), Decimal("0"), {})
    assert got[1][1]["outcome"] == "CANCELED" and got[1][1]["r_multiple"] is None


def test_eod_event_carries_refusals_by_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    from app import orb_eod
    got: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(desk_events, "emit", lambda t, d=None, **kw: got.append((t, kw)))
    rows = [{"reason": "CANDLE_CLOSE_REJECTED", "n": 4}, {"reason": "LAST_TRADE_UNAVAILABLE", "n": 1}]
    result = MagicMock()
    result.mappings.return_value.all.return_value = rows
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=db)
    ctx.__aexit__ = AsyncMock(return_value=None)
    sess = MagicMock(session_id="s1", realized_pnl=Decimal("83.10"), entries_halt_reason="",
                     session_stats={"attempted": 9})
    with patch.object(orb_eod, "_sessions", MagicMock(return_value=ctx)):
        asyncio.run(orb_eod._emit_eod(D, sess))
    t, data = got[0]
    assert t == "session.eod" and data["refusals"] == {"CANDLE_CLOSE_REJECTED": 4,
                                                       "LAST_TRADE_UNAVAILABLE": 1}
    jsonschema.validate(envelope(t, D, data), SCHEMA)


def test_hooks_are_wired_after_their_state_change() -> None:
    src = {m: (ROOT / "app" / f"{m}.py").read_text() for m in
           ("orb_worker", "orb_session", "orb_stops", "orb_fills", "orb_risk", "orb_eod")}
    assert '"session.start"' in src["orb_worker"]
    # go/no-go after the freeze transaction, not inside it
    s = src["orb_session"]
    assert s.index("sess.candidates = await finalize_candidates(") < s.index('"session.go_nogo"')
    st = src["orb_stops"]
    assert st.index("protection_placed symbol") < st.index('"entry.filled"')
    f = src["orb_fills"]
    assert f.index("if not was_first_close:") < f.index("    _emit_exit(position_id, sym, cum_buy_qty")
    assert src["orb_risk"].count('"session.halt"') == 2
    assert "await _emit_eod(session_date, sess)" in src["orb_eod"]
