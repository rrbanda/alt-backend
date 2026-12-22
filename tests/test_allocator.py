"""Monthly ETF allocator (D2 balanced trend): the rule, sizing, scheduling, and a full
month cycle against real PostgreSQL (TEST_DATABASE_URL; skipped without it) with a fake
broker: rebalance once, fills into the ledger, dividends credited once, reruns are safe."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.allocator import d2, runner

UP = [100 + i * 0.1 for i in range(260)]          # last close above its 200-day mean
DOWN = [200 - i * 0.1 for i in range(260)]        # last close below it


# ── the rule ──────────────────────────────────────────────────────────────────

def test_both_sleeves_in_uptrend_hold_ivv_and_ief() -> None:
    w, detail = d2.decide({"SPY": UP, "IEF": UP})
    assert w == {"IVV": 0.6, "IEF": 0.4}
    assert detail["SPY"]["in_uptrend"] == 1.0


def test_a_sleeve_in_downtrend_moves_to_tbills() -> None:
    assert d2.decide({"SPY": DOWN, "IEF": UP})[0] == {"BIL": 0.6, "IEF": 0.4}
    w = d2.decide({"SPY": DOWN, "IEF": DOWN})[0]
    assert set(w) == {"BIL"} and w["BIL"] == pytest.approx(1.0)


def test_signal_uses_spy_but_holds_ivv() -> None:
    # ORB trades SPY in the shared account, so the S&P sleeve is held as IVV
    assert "SPY" not in d2.HELD_SYMBOLS and "IVV" in d2.HELD_SYMBOLS
    assert d2.SIGNAL_SYMBOLS == ("SPY", "IEF")


def test_never_guesses_a_trend_on_short_history() -> None:
    with pytest.raises(ValueError):
        d2.decide({"SPY": UP[:150], "IEF": UP})


def test_held_symbols_are_not_orb_symbols() -> None:
    assert set(d2.HELD_SYMBOLS) == {"IVV", "IEF", "BIL"}


# ── scheduling and sizing ─────────────────────────────────────────────────────

DEC = [date(2026, 12, d) for d in (28, 29, 30, 31)] + [date(2027, 1, 4), date(2027, 1, 5)]


def test_last_trading_day_of_month() -> None:
    assert runner.is_last_trading_day_of_month(date(2026, 12, 31), DEC)
    assert not runner.is_last_trading_day_of_month(date(2026, 12, 30), DEC)
    assert not runner.is_last_trading_day_of_month(date(2027, 1, 1), DEC)  # holiday


def test_whole_shares_never_exceed_the_sleeve() -> None:
    prices = {"IVV": Decimal("612.50"), "IEF": Decimal("95.10"), "BIL": Decimal("91.60")}
    t = runner.target_shares(Decimal("45000"), {"IVV": 0.6, "IEF": 0.4}, prices)
    assert t == {"IVV": 44, "IEF": 189}
    assert sum(Decimal(q) * prices[s] for s, q in t.items()) <= Decimal("45000")


def test_order_plan_sells_before_buys() -> None:
    plan = runner.order_plan({"IVV": 44, "IEF": 189}, {"BIL": 294, "IEF": 189})
    assert plan == [("IVV", "sell", 44), ("BIL", "buy", 294)]


# ── a full month against real PostgreSQL ──────────────────────────────────────

class FakeBroker:
    def __init__(self) -> None:
        self.prices = {"IVV": 600.0, "IEF": 95.0, "BIL": 91.5}
        self.orders: dict[str, dict] = {}
        self.dividends: list[dict] = []

    async def get_bars(self, symbols, start, end, **kw):
        return {s: [{"c": c} for c in UP] for s in symbols}

    async def get_latest_trade(self, sym, feed="iex"):
        return {"p": self.prices[sym]}

    async def submit_market_on_close(self, symbol, side, qty, client_order_id):
        self.orders.setdefault(client_order_id, {"symbol": symbol, "side": side, "qty": qty})
        return SimpleNamespace(status="accepted", broker_order_id="b-" + client_order_id)

    async def get_order_state(self, cid):
        o = self.orders.get(cid)
        if o is None:
            return None
        return SimpleNamespace(status="filled", filled_qty=o["qty"],
                               avg_price=Decimal(str(self.prices[o["symbol"]])))

    async def get_cash_dividends(self, symbols, start, end):
        return [d for d in self.dividends if d["symbol"] in symbols]


pg = pytest.mark.asyncio


async def _ledger(engine, day: date) -> dict:
    async with engine.connect() as cx:
        return dict((await cx.execute(text(
            "SELECT holdings, cash_usd, nav_usd, dividends_usd FROM alloc_ledger WHERE day=:d"),
            {"d": day})).mappings().one())


@pg
async def test_month_cycle_rebalance_fills_dividends_and_reruns(engine) -> None:
    broker = FakeBroker()
    days = [date(2026, 12, 30), date(2026, 12, 31), date(2027, 1, 4)]
    with patch.object(runner, "_sessions", async_sessionmaker(engine, expire_on_commit=False)), \
         patch.object(runner.settings, "ALTOGUARDA_ALLOCATOR_CAPITAL_USD", 45000.0):
        assert await runner.rebalance(broker, date(2026, 12, 31), days) == "submitted"
        assert await runner.rebalance(broker, date(2026, 12, 31), days) == "already_rebalanced"
        assert len(broker.orders) == 2                       # IVV and IEF buys, once each
        nav1 = await runner.daily_ledger(broker, date(2026, 12, 31))
        nav1_again = await runner.daily_ledger(broker, date(2026, 12, 31))   # rerun-safe
        assert nav1 == nav1_again == Decimal("45000.0")
        l1 = await _ledger(engine, date(2026, 12, 31))
        assert l1["holdings"] == {"IVV": 45, "IEF": 189}
        assert Decimal(str(l1["cash_usd"])) == Decimal("45000") - 45 * 600 - 189 * 95
        # IEF goes ex-dividend on Jan 4: credited on shares held at the prior close, once
        broker.dividends = [{"symbol": "IEF", "ex_date": "2027-01-04", "rate": 0.30}]
        broker.prices["IVV"] = 606.0
        nav2 = await runner.daily_ledger(broker, date(2027, 1, 4))
        nav2_again = await runner.daily_ledger(broker, date(2027, 1, 4))
        assert nav2 == nav2_again
        l2 = await _ledger(engine, date(2027, 1, 4))
        assert Decimal(str(l2["dividends_usd"])) == Decimal("56.7")    # 0.30 x 189
        assert nav2 == Decimal("45000.0") + 45 * 6 + Decimal("56.7")
    from prometheus_client import REGISTRY
    assert REGISTRY.get_sample_value("allocator_nav_usd") == pytest.approx(float(nav2))
    assert REGISTRY.get_sample_value("allocator_last_ledger_timestamp_seconds") > 0
    assert REGISTRY.get_sample_value("allocator_last_rebalance_timestamp_seconds") > 0
    async with engine.connect() as cx:
        st = await cx.scalar(text("SELECT status FROM alloc_rebalances"))
        n_applied = await cx.scalar(text("SELECT count(*) FROM alloc_orders WHERE applied_on IS NOT NULL"))
    assert st == "submitted" and n_applied == 2


@pg
async def test_interrupted_rebalance_resumes_without_duplicates(engine) -> None:
    broker = FakeBroker()
    days = [date(2027, 1, 28), date(2027, 1, 29)]
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    with patch.object(runner, "_sessions", sessions):
        async with sessions.begin() as db:            # a crash after planning, before submitting
            await db.execute(text(
                "INSERT INTO alloc_rebalances (id, strategy, month, signal_date, signals, weights, "
                "target_shares, nav_usd, status) VALUES ('d2-balanced-trend:2027-01', "
                "'d2-balanced-trend', '2027-01', DATE '2027-01-28', '{}', '{}', '{}', 45000, "
                "'submitting')"))
            await db.execute(text(
                "INSERT INTO alloc_orders (client_order_id, rebalance_id, symbol, side, qty, status) "
                "VALUES ('d2-2027-01-BIL-buy', 'd2-balanced-trend:2027-01', 'BIL', 'buy', 10, 'planned')"))
        assert await runner.rebalance(broker, date(2027, 1, 29), days) == "resumed"
        assert await runner.rebalance(broker, date(2027, 1, 29), days) == "already_rebalanced"
    assert list(broker.orders) == ["d2-2027-01-BIL-buy"]
