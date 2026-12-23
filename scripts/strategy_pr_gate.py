#!/usr/bin/env python3
"""Gate for agent-written strategy PRs (ADR-010 §3): one new strategy package, nothing else.

    python scripts/strategy_pr_gate.py [--base origin/main]

Passes only when every changed file is under ``app/strategies/<id>/`` or
``tests/strategies/<id>/`` for exactly one ``<id>`` that is not a reference strategy, the
registry or the package's ``__init__`` above it. Then the package must define
``build() -> Strategy`` in ``strategy.py`` and ship ``test_vectors.json`` (from the approved
spec), and the full conformance kit must pass. CI runs it on ``agent/*`` branches and on PRs
labelled ``agent-pr``.
"""

from __future__ import annotations

import argparse
import importlib
import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backtest.strategy_sim.conformance import strategy_package  # noqa: E402

__all__ = ["strategy_package"]

def changed_files(base: str) -> list[str]:
    out = subprocess.run(["git", "diff", "--name-only", f"{base}...HEAD"], cwd=ROOT,
                         check=True, capture_output=True, text=True).stdout
    return [line for line in out.splitlines() if line.strip()]


def conformance(package: str) -> dict[str, object]:
    from backtest.strategy_sim.conformance import check_purity, run_all

    pkg_dir = ROOT / "app" / "strategies" / package
    module = f"app.strategies.{package}"
    purity = check_purity(pkg_dir, module)
    if not purity.passed:                      # never import code that failed the static rules
        return {"passed": False, "checks": [purity.__dict__]}
    if not (pkg_dir / "test_vectors.json").exists():
        return {"passed": False, "checks": [{"name": "test_vectors", "passed": False,
                                             "detail": "test_vectors.json is required"}]}
    build: Callable[[], object] | None = getattr(
        importlib.import_module(f"{module}.strategy"), "build", None)
    if build is None:
        return {"passed": False, "checks": [{"name": "build", "passed": False,
                                             "detail": "strategy.py must define build()"}]}
    return run_all(build, pkg_dir, module).to_json()  # type: ignore[arg-type]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base", default="origin/main")
    args = ap.parse_args(argv)
    package, problems = strategy_package(changed_files(args.base))
    if package is None:
        print("strategy PR gate: FAIL\n  " + "\n  ".join(problems))
        return 1
    report = conformance(package)
    print(json.dumps(report, indent=1))
    print(f"strategy PR gate: {'PASS' if report['passed'] else 'FAIL'} ({package})")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
