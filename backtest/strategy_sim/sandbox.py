"""Run one pre-registered trial step for one strategy, inside the sandbox (ADR-010 §4).

    python -IB scripts/strategy_sandbox.py --job /job/job.json --out /out

The host (``backtest/strategy_sim/lab_runner.py``) starts this in a container with no network,
a read-only root and read-only data, no secrets, and CPU/memory/time caps. The candidate's
code is the read-only checkout at the PR's pinned commit. This entrypoint:

1. refuses to run if the network is reachable (the sandbox is misconfigured);
2. runs the conformance kit; static purity first, so impure code is never imported;
3. runs the step (``development``, or ``holdout`` with development's passing result);
4. writes ``result.json`` to ``--out``. Exit 0 = the step completed (pass or fail);
   2 = refused or invalid (the reason is in the result).

Job (JSON)::

    {"job_id": "...", "package": "qqq_trend" | null, "strategy_id": "d2-balanced-trend" | null,
     "step": "development" | "holdout", "template": "beat-cash-v1", "pass_overrides": {},
     "global_trials": {"n_trials": 57, "sharpe_values": [...]},
     "development_result": {...}}            # holdout only

``package`` names a candidate under ``app/strategies/<package>/`` (``strategy.build()``);
``strategy_id`` names a registered strategy.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import socket
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from app.strategy_sdk import Strategy, StrategyManifest

ROOT = Path(__file__).resolve().parents[2]
EXIT_DONE, EXIT_REFUSED = 0, 2


class SandboxRefused(RuntimeError):
    pass


def network_reachable(host: str = "1.1.1.1", port: int = 53, timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _resolve(job: Mapping[str, Any]) -> tuple[Callable[[], Strategy], Path, str]:
    from app.strategies.registry import REGISTRY
    from backtest.strategy_sim.conformance import check_purity

    if job.get("strategy_id"):
        if job["strategy_id"] not in REGISTRY:
            raise SandboxRefused(f"{job['strategy_id']!r} is not registered")
        package, factory = REGISTRY[job["strategy_id"]]
    else:
        package = str(job.get("package") or "")
        if not package.isidentifier() or package.startswith("_"):
            raise SandboxRefused(f"bad package name {package!r}")
        pkg_dir = ROOT / "app" / "strategies" / package
        purity = check_purity(pkg_dir, f"app.strategies.{package}")
        if not purity.passed:
            raise SandboxRefused(f"purity: {purity.detail}")
        build = getattr(importlib.import_module(f"app.strategies.{package}.strategy"),
                        "build", None)
        if not callable(build):
            raise SandboxRefused("strategy.py must define build()")
        factory = build
    return factory, ROOT / "app" / "strategies" / package, f"app.strategies.{package}"


def run_job(job: Mapping[str, Any], panel_loader: Callable[[StrategyManifest], Any]
            ) -> dict[str, Any]:
    from backtest.strategy_sim import trial
    from backtest.strategy_sim.conformance import run_all

    step = job.get("step")
    if step not in ("development", "holdout"):
        raise SandboxRefused(f"unknown step {step!r}")
    template_id = str(job.get("template", ""))
    if template_id not in trial.TEMPLATES:
        raise SandboxRefused(f"unknown pass template {template_id!r}")
    template = trial.tightened(trial.TEMPLATES[template_id], job.get("pass_overrides"))
    factory, pkg_dir, module = _resolve(job)
    report = run_all(factory, pkg_dir, module)
    out: dict[str, Any] = {"job_id": job.get("job_id"), "conformance": report.to_json()}
    if not report.passed:
        return {**out, "status": "invalid", "reason": "conformance failed"}
    strategy = factory()
    panel = panel_loader(strategy.manifest)
    if step == "development":
        g = job.get("global_trials") or {}
        trials = trial.GlobalTrials(int(g["n_trials"]),
                                    tuple(float(x) for x in g.get("sharpe_values", [])))
        result = trial.run_development(panel, strategy, template, trials)
    else:
        result = trial.run_holdout(panel, strategy, template, job.get("development_result") or {})
    return {**out, "status": "completed", "result": result}


def default_panel_loader(manifest: StrategyManifest) -> Any:
    from app.swing.rules import S1
    from backtest.swing.data import build_instrument_panel, build_panel

    base = Path(os.environ.get("SWING_BASE_DATA", "/data/holdout_data"))
    swing = Path(os.environ.get("SWING_DATA_DIR", "/data/swing_v4"))
    if not manifest.uses_stock_universe:          # ETF allocators: a fraction of the memory
        return build_instrument_panel(base, swing, manifest.instruments)
    return build_panel(base, swing, S1, instruments=manifest.instruments)


def main(argv: list[str] | None = None) -> int:
    from backtest.strategy_sim.trial import TrialRefused

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--job", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args(argv)
    job = json.loads(args.job.read_text())
    try:
        if network_reachable() and os.environ.get("STRATEGY_SANDBOX_ALLOW_NETWORK") != "1":
            raise SandboxRefused("network is reachable: refusing to run candidate code")
        doc = run_job(job, default_panel_loader)
        code = EXIT_DONE if doc["status"] == "completed" else EXIT_REFUSED
    except (SandboxRefused, TrialRefused) as exc:
        doc, code = {"job_id": job.get("job_id"), "status": "refused", "reason": str(exc)}, \
            EXIT_REFUSED
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "result.json").write_text(json.dumps(doc, indent=1, default=str))
    print(json.dumps({k: doc.get(k) for k in ("job_id", "status", "reason")}))
    return code


if __name__ == "__main__":
    sys.exit(main())
