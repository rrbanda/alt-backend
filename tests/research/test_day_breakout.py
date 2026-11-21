from datetime import datetime, timedelta

import pytest

from app.research import day_breakout as orb


@pytest.mark.parametrize(
    "fault,expected",
    [
        ("none", "CONFIRMED"),
        ("future_bar", "CONFIRMED"),
        ("missing_minute", "UNAVAILABLE"),
        ("future_quote", "UNAVAILABLE"),
        ("stale", "UNAVAILABLE"),
        ("wide", "WATCHING"),
        ("weak", "WATCHING"),
        ("reversal", "INVALIDATED"),
        ("baseline", "UNAVAILABLE"),
    ],
)
def test_asof_evaluation(fault, expected):
    at = datetime.fromisoformat("2026-11-19T09:47:04-05:00")
    sessions = orb.windows(at.date())
    op = sessions[-1][0]
    bars = {op + i * orb.MIN: dict(h="100", l="99", c="99", v="100") for i in range(18)}
    bars[op + 16 * orb.MIN].update(c="101", v="150")
    q = dict(t=at.isoformat(), bp="101", ap="101.05", bs=1, **{"as": 1}, bx="V", ax="V", c=["R"])
    vols = ["100"] * 5
    if fault == "future_bar":
        bars[op + 17 * orb.MIN].update(c="1", v="1")
    if fault == "future_quote":
        q["t"] = (at + timedelta(seconds=1)).isoformat()
    if fault == "missing_minute":
        del bars[op]
    if fault == "baseline":
        vols.pop()
    if fault == "stale":
        q["t"] = (at - timedelta(seconds=10)).isoformat()
    if fault == "wide":
        q["ap"] = "105"
    if fault == "weak":
        bars[op + 16 * orb.MIN]["v"] = "149"
    if fault == "reversal":
        bars[op + 15 * orb.MIN]["c"] = "101"
        bars[op + 16 * orb.MIN]["c"] = "99"
    r = orb.evaluate("MSFT", at, sessions, bars, vols, q)
    assert r["state"] == expected
    if expected == "CONFIRMED":
        assert r["expiresAt"] == at + timedelta(seconds=10)


@pytest.mark.parametrize(
    "stamp,state",
    [
        ("2026-11-19T09:45:59-05:00", "WATCHING"),
        ("2026-11-26T10:00:00-05:00", "EXPIRED"),
    ],
)
async def test_no_market_fetch_before_eligible_bar_or_on_holiday(monkeypatch, stamp, state):
    # Use a frozen later clock so future pilot holidays are testable now.
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat("2026-11-28T12:00:00+00:00")

    monkeypatch.setattr(orb, "datetime", Clock)
    monkeypatch.setattr(orb, "bars_between", lambda *_: pytest.fail("unexpected data call"))

    async def membership(*args):
        return ["TEST"], {"id": "fixture", "capturedAt": datetime.fromisoformat(stamp)}

    monkeypatch.setattr(orb.day_universe, "resolve", membership)
    result = await orb.scan(None, "test", datetime.fromisoformat(stamp))
    assert all(r["state"] == state for r in result["items"])


def test_activity_ranking_excludes_untradable_and_nonexchange_names():
    rows = [
        dict(symbol=s, volume=v)
        for s, v in [("TESTC", 10), ("TESTB", 30), ("TESTA", 30), ("TESTD", 40)]
    ]
    assets = [
        dict(
            symbol=r["symbol"],
            id=r["symbol"],
            exchange="OTC" if i == 2 else "NASDAQ",
            status="active",
            tradable=i != 3,
            **{"class": "us_equity"},
        )
        for i, r in enumerate(rows)
    ]
    assert [r["symbol"] for r in orb.day_universe.choose(rows, assets)] == ["TESTB", "TESTC"]


async def test_missing_minutes_are_not_provider_errors_or_other_symbols_gaps(monkeypatch):
    at = datetime.fromisoformat("2026-11-19T09:48:01-05:00")
    op = orb.windows(at.date())[-1][0]

    async def membership(*args):
        return ["GAP", "OK"], {"id": "test", "capturedAt": at}

    async def get(symbols, start, end):
        full = {
            start + i * orb.MIN: dict(h="10", l="9", v=10, c="9")
            for i in range(int((end - start) / orb.MIN) + 1)
        }
        gap = full.copy()
        if start == op:
            del gap[op + 2 * orb.MIN]
        if end < op:
            gap = {}
        return {"GAP": gap, "OK": full}

    monkeypatch.setattr(orb.day_universe, "resolve", membership)
    monkeypatch.setattr(orb, "bars_between", get)
    monkeypatch.setattr(orb, "quote_at", lambda *_: pytest.fail("quote not required"))
    gap, ok = (await orb.scan(None, "test", at))["items"]
    assert ok["reason"] == "NO_NEW_CROSS"
    issues = gap["evidence"]["inputIssues"]
    assert issues[0] == dict(
        stage="OPENING_RANGE", cause="BAR_NOT_RETURNED", minutes=[(op + 2 * orb.MIN).isoformat()]
    )
    assert sum(i["stage"] == "BASELINE" for i in issues) == 5


@pytest.mark.parametrize("code,calls", [("ALPACA_UNAVAILABLE", 2), ("ALPACA_RATE_LIMITED", 1)])
async def test_bounded_read_retry(monkeypatch, code, calls):
    attempts = []

    async def get(*args):
        attempts.append(args)
        if len(attempts) == 1:
            raise orb.HTTPException(503, {"error": code})
        return {"X": {}}

    monkeypatch.setattr(orb, "bars_between", get)
    data, error = await orb.fetch_window(["X"], None, None)
    assert len(attempts) == calls
    assert (data, error) == (({"X": {}}, None) if calls == 2 else ({}, code))
