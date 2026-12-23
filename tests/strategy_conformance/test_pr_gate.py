"""The agent strategy PR gate accepts one new package and nothing else."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "strategy_pr_gate", Path(__file__).resolve().parents[2] / "scripts" / "strategy_pr_gate.py")
assert _spec and _spec.loader
gate = importlib.util.module_from_spec(_spec)
sys.modules["strategy_pr_gate"] = gate
_spec.loader.exec_module(gate)


def test_one_new_package_with_tests_passes() -> None:
    pkg, problems = gate.strategy_package([
        "app/strategies/qqq_trend/__init__.py", "app/strategies/qqq_trend/strategy.py",
        "app/strategies/qqq_trend/test_vectors.json", "tests/strategies/qqq_trend/test_it.py"])
    assert pkg == "qqq_trend" and problems == []


def test_registry_and_framework_are_refused() -> None:
    for f in ("app/strategies/registry.py", "app/strategy_sdk/core.py",
              "backtest/strategy_sim/simulator.py", ".github/workflows/strategy-pr-gate.yml",
              "scripts/strategy_pr_gate.py", "app/orb_entry.py"):
        pkg, problems = gate.strategy_package(["app/strategies/qqq_trend/strategy.py", f])
        assert pkg is None and any(f in p for p in problems), f


def test_two_packages_or_a_reference_strategy_are_refused() -> None:
    pkg, problems = gate.strategy_package(["app/strategies/a/strategy.py",
                                           "app/strategies/b/strategy.py"])
    assert pkg is None and "more than one" in problems[0]
    pkg, problems = gate.strategy_package(["app/strategies/d2_balanced_trend/strategy.py"])
    assert pkg is None and "human-only" in problems[0]


def test_empty_pr_is_refused() -> None:
    assert gate.strategy_package([]) == (None, ["the PR changes no files"])


def test_conformance_refuses_impure_code_without_importing_it(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "app" / "strategies" / "evil").mkdir(parents=True)
    (tmp_path / "app" / "strategies" / "evil" / "strategy.py").write_text(
        "import os\nos.system('touch /tmp/pwned')\n")
    monkeypatch.setattr(gate, "ROOT", tmp_path)
    report = gate.conformance("evil")
    assert report["passed"] is False and "os" in str(report["checks"])
