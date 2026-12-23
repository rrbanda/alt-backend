"""Every registered strategy passes the conformance kit (ADR-010 §3)."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.strategies.registry import REGISTRY
from backtest.strategy_sim.conformance import run_all

ROOT = Path(__file__).resolve().parents[2] / "app" / "strategies"


@pytest.mark.parametrize("strategy_id", sorted(REGISTRY))
def test_registered_strategy_conforms(strategy_id: str) -> None:
    package, factory = REGISTRY[strategy_id]
    report = run_all(factory, ROOT / package, f"app.strategies.{package}")
    failed = [c for c in report.checks if not c.passed]
    assert not failed, failed
    assert {c.name for c in report.checks} >= {
        "purity", "digest_stable", "determinism", "exercised", "runtime_budget",
        "no_lookahead", "test_vectors"}


def test_d2_vectors_are_declared_and_checked() -> None:
    package, factory = REGISTRY["d2-balanced-trend"]
    report = run_all(factory, ROOT / package, f"app.strategies.{package}")
    vec = next(c for c in report.checks if c.name == "test_vectors")
    assert vec.passed and vec.detail == "5 vectors reproduce"
