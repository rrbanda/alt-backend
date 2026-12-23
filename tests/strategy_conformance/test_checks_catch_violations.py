"""Each conformance check fails on a strategy that breaks its rule."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.strategies.d2_balanced_trend import D2BalancedTrend
from app.strategy_sdk import (
    CASH,
    NO_DECISIONS,
    BookView,
    Decisions,
    MarketView,
    Rebalance,
    StrategyManifest,
)
from backtest.strategy_sim import conformance as c
from backtest.strategy_sim.synthetic import synthetic_panel

MANIFEST = StrategyManifest("bad", "0", {}, instruments=("SPY",))


@pytest.mark.parametrize(("source", "needle"), [
    ("import os\n", "import os"),
    ("from subprocess import run\n", "subprocess"),
    ("import random\n", "random"),
    ("from datetime import datetime\n", "datetime"),
    ("x = open('f')\n", "'open'"),
    ("eval('1')\n", "'eval'"),
    ("v = getattr(object, 'x')\n", "'getattr'"),
    ("def f(view):\n    return view._s.p.close\n", "private attribute '_s'"),
    ("y = ().__class__.__subclasses__()\n", "__class__"),
    ("from .. import other\n", "leave the strategy package"),
    ("def f():\n    global N\n", "global"),
    ("import app.execution.alpaca\n", "app.execution"),
])
def test_purity_rejects(source: str, needle: str) -> None:
    problems = c.check_purity_source(source, "app.strategies.x")
    assert problems and any(needle in p for p in problems), problems


def test_purity_accepts_sdk_and_own_package_and_self_privates() -> None:
    src = ("from __future__ import annotations\nimport math\nfrom dataclasses import dataclass\n"
           "from app.strategy_sdk import Decisions\nfrom app.strategy_sdk import indicators\n"
           "from app.strategies.x.helpers import h\nfrom .helpers import g\n"
           "class S:\n    def __init__(self):\n        self._n = 1\n"
           "    def f(self):\n        super().__init__()\n        return self._n\n")
    assert c.check_purity_source(src, "app.strategies.x") == []


def test_purity_of_a_package_dir(tmp_path: Path) -> None:
    (tmp_path / "strategy.py").write_text("import socket\n")
    r = c.check_purity(tmp_path, "app.strategies.bad")
    assert not r.passed and "socket" in r.detail


class _Cheat:
    """Reads tomorrow's close through the simulator's internals (what purity forbids)."""

    manifest = MANIFEST

    def decide(self, view: MarketView, book: BookView) -> Decisions:
        sim, row = view._s, view._row  # type: ignore[attr-defined]
        if row + 1 < len(sim.p.spy_close) and sim.p.spy_close[row + 1] > sim.p.spy_close[row]:
            return Decisions(rebalance=Rebalance({"SPY": 1.0}))
        return Decisions(rebalance=Rebalance({CASH: 1.0}))


class _Counter:
    """Nondeterministic across instances: shares a class-level counter."""

    manifest = MANIFEST
    calls: list[int] = []

    def decide(self, view: MarketView, book: BookView) -> Decisions:
        self.calls.append(1)
        w = 1.0 if len(self.calls) % 7 == 0 else 0.5
        return Decisions(rebalance=Rebalance({"SPY": w}))


class _Slow:
    manifest = MANIFEST

    def decide(self, view: MarketView, book: BookView) -> Decisions:
        sum(i * i for i in range(100_000))
        return NO_DECISIONS


def test_no_lookahead_catches_a_peek_at_tomorrow() -> None:
    r = c.check_no_lookahead(_Cheat, synthetic_panel(MANIFEST))
    assert not r.passed and "changed" in r.detail


def test_determinism_catches_shared_state() -> None:
    _Counter.calls.clear()
    results = {x.name: x for x in c.check_determinism_and_budget(_Counter,
                                                                 synthetic_panel(MANIFEST))}
    assert not results["determinism"].passed


def test_budget_catches_a_slow_strategy(monkeypatch: pytest.MonkeyPatch) -> None:
    panel = synthetic_panel(MANIFEST, start="2015-01-01", end="2016-06-30")
    monkeypatch.setattr(c, "SIM_WINDOW", ("2016-02-01", "2016-06-30"))
    monkeypatch.setattr(c, "MAX_MEAN_DECIDE_MS", 1.0)
    results = {x.name: x for x in c.check_determinism_and_budget(_Slow, panel)}
    assert not results["runtime_budget"].passed
    assert not results["exercised"].passed


def test_vectors_catch_a_wrong_expectation() -> None:
    vectors: dict[str, Any] = {"vectors": [{
        "name": "wrong", "day": "2024-05-30",
        "instruments": {"SPY": {"geometric": [400, 0.0005, 260]},
                        "IEF": {"geometric": [95, 0.0002, 260]}},
        "expect": {"rebalance": {"SPY": 1.0}}}]}
    r = c.check_test_vectors(D2BalancedTrend, vectors)
    assert not r.passed and "wrong" in r.detail


def test_vector_day_must_be_a_weekday() -> None:
    v = {"day": "2024-06-01", "instruments": {"SPY": [1.0, 2.0]}, "expect": {}}
    assert c.run_vector(D2BalancedTrend(), v) == ["2024-06-01 is not a weekday"]


def test_series_generators() -> None:
    assert c.expand_series({"linear": [1, 1, 3], "then": [9]}) == [1.0, 2.0, 3.0, 9.0]
    assert c.expand_series({"geometric": [100, 0.1, 2]}) == [100.0, pytest.approx(110.0)]
    with pytest.raises(ValueError):
        c.expand_series({"sine": [1]})


def test_purity_failure_stops_before_running(tmp_path: Path) -> None:
    (tmp_path / "strategy.py").write_text("import os\n")
    report = c.run_all(D2BalancedTrend, tmp_path, "app.strategies.bad")
    assert not report.passed and [x.name for x in report.checks] == ["purity"]
    assert report.to_json()["passed"] is False
