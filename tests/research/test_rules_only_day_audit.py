from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from scripts import rules_only_day_audit as audit


async def test_untimed_breakout_never_uses_later_prices():
    slot = datetime(2026, 11, 20, 16, 56, tzinfo=UTC)
    row = await audit.run_signal(
        SimpleNamespace(id="test", slot=slot, baseline={}),
        dict(symbol="EX", signalId="original"),
        slot,
    )
    assert row["state"] == "DECISION_TIME_UNKNOWN" and "netPnlUsd" not in row


@pytest.mark.parametrize("fault", ["none", "empty", "truncated", "out_of_order"])
async def test_print_diagnostic_requires_complete_ordered_pages(monkeypatch, fault):
    t = datetime(2026, 11, 20, 16, 56, tzinfo=UTC)

    def row(offset, price):
        return dict(t=(t + timedelta(seconds=offset)).isoformat(), x="V", p=price)

    async def read(path, p, market):
        assert market and p["feed"] == "iex"
        later = "page_token" in p
        return dict(
            symbol="EX",
            trades=[]
            if fault == "empty"
            else [row(0, "1"), row(2, "10")]
            if not later
            else [row(1 if fault == "out_of_order" else 3, "8")],
            next_page_token="more" if not later or fault == "truncated" else None,
        )

    monkeypatch.setattr(audit.market, "read", read)
    if fault in {"truncated", "out_of_order"}:
        with pytest.raises(ValueError):
            await audit.trade_path("EX", t, t + timedelta(seconds=10), D(9))
    else:
        r = await audit.trade_path("EX", t, t + timedelta(seconds=10), D(9))
        assert r["state"] == ("NO_PRINTS" if fault == "empty" else "PRINT_AT_OR_BELOW_STOP")
        assert r["minimumIexPrintUsd"] == (None if fault == "empty" else "8")
