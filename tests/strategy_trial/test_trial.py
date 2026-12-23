"""Pre-registered trial rules: templates only tighten, holdout gated on development."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from app.strategies.d2_balanced_trend import D2BalancedTrend
from backtest.strategy_sim import sandbox, trial
from backtest.strategy_sim.synthetic import synthetic_panel

T = trial.TEMPLATES["beat-cash-v1"]
PANEL = synthetic_panel(D2BalancedTrend().manifest, seed=3, start="2015-06-01",
                        end="2026-12-31")
TRIALS = trial.GlobalTrials(56, (0.3, 0.5, -0.6, 0.2))


def test_overrides_may_only_tighten() -> None:
    t = trial.tightened(T, {"cagr_margin_vs_bil": 0.05, "max_drawdown": -0.10,
                            "max_turnover": 4, "holdout_years_above_bil": 3})
    assert (t.cagr_margin_vs_bil, t.max_drawdown, t.max_turnover) == (0.05, -0.10, 4.0)
    for bad in ({"cagr_margin_vs_bil": 0.01}, {"max_drawdown": -0.30}, {"max_turnover": 50},
                {"min_deflated_sharpe": 0.5}, {"holdout_years_above_bil": 1},
                {"must_survive_stress": False}, {"beat_equal_risk_blend": False},
                {"n_trials": 1}):
        with pytest.raises(trial.TrialRefused):
            trial.tightened(T, bad)


def test_global_trials_counts_hypotheses_not_benchmarks(tmp_path: Path) -> None:
    for name, body in {
        "T-a": "arms:\n- name: A\n  change: x\n  results:\n    2017-2023 base:\n      sharpe_ann: 0.4\n"
               "    2017-2023 stress:\n      sharpe_ann: 0.1\n- name: B_BIL\n  change: benchmark BIL\n"
               "  results:\n    2016-2023:\n      sharpe: 5.9\n",
        "T-b": "trials_counted: 12\narms:\n- name: S\n  change: y\n  results:\n    2024-2026:\n"
               "      sharpe: 2.0\n    development:\n      base:\n        sharpe_ann_base: -0.2\n",
    }.items():
        (tmp_path / "trials" / name).mkdir(parents=True)
        (tmp_path / "trials" / name / "trial.yaml").write_text(body)
    g = trial.global_trials(tmp_path)
    assert g.n_trials == 1 + 12 + 1
    assert g.sharpe_values == (0.4, -0.2)


def test_development_then_holdout_on_synthetic_data() -> None:
    dev = trial.run_development(PANEL, D2BalancedTrend(), T, TRIALS)
    assert dev["strategy_digest"] == D2BalancedTrend().manifest.digest()
    assert set(dev["checks"]) >= {"cagr_vs_bil", "max_drawdown", "beats_equal_risk_blend",
                                  "turnover", "deflated_sharpe", "stress_cagr_vs_bil"}
    assert dev["n_trials"] == 56 and dev["runs"]["stress"]["cagr"] <= dev["runs"]["base"]["cagr"]
    if not dev["pass"]:
        with pytest.raises(trial.TrialRefused, match="did not pass"):
            trial.run_holdout(PANEL, D2BalancedTrend(), T, dev)
    forced = {**dev, "pass": True}
    hold = trial.run_holdout(PANEL, D2BalancedTrend(), T, forced)
    assert hold["step"] == "holdout" and "years_above_bil" in hold["checks"]
    rec = trial.trial_record("T-2026-12-24-x", "allocation", "h", "c", "2026-12-24", "abc",
                             "daily-sip-2015-2026", forced, hold)
    assert rec["verdict"] in ("pass", "fail") and rec["arms"][0]["results"]["holdout stress"]


def test_holdout_refuses_other_digest_or_rule() -> None:
    dev: dict[str, Any] = {"step": "development", "pass": True,
                           "strategy_digest": "nope", "template": asdict(T)}
    with pytest.raises(trial.TrialRefused, match="digest"):
        trial.run_holdout(PANEL, D2BalancedTrend(), T, dev)
    dev["strategy_digest"] = D2BalancedTrend().manifest.digest()
    with pytest.raises(trial.TrialRefused, match="pass rule"):
        trial.run_holdout(PANEL, D2BalancedTrend(), trial.tightened(T, {"max_turnover": 2}), dev)


def test_failed_development_record_says_why() -> None:
    dev = trial.run_development(PANEL, D2BalancedTrend(), T, TRIALS)
    dev = {**dev, "pass": False, "checks": {**dev["checks"], "deflated_sharpe": False}}
    rec = trial.trial_record("T-2026-12-24-x", "allocation", "h", "c", "2026-12-24", "abc",
                             "d", dev)
    assert rec["verdict"] == "fail" and "deflated_sharpe" in rec["verdict_reason"]
    assert "not opened" in rec["preregistered"]["validation_window"]


# ── sandbox entry ─────────────────────────────────────────────────────────────

def _job(**kw: Any) -> dict[str, Any]:
    return {"job_id": "j1", "strategy_id": "d2-balanced-trend", "step": "development",
            "template": "beat-cash-v1",
            "global_trials": {"n_trials": 56, "sharpe_values": [0.3, -0.6]}, **kw}


def test_sandbox_runs_a_registered_strategy() -> None:
    doc = sandbox.run_job(_job(), lambda instruments: PANEL)
    assert doc["status"] == "completed" and doc["conformance"]["passed"]
    assert doc["result"]["step"] == "development"


@pytest.mark.parametrize(("job", "needle"), [
    ({"step": "live"}, "unknown step"),
    ({"template": "anything-goes"}, "unknown pass template"),
    ({"pass_overrides": {"max_drawdown": -0.5}}, "relaxes"),
    ({"strategy_id": "nope"}, "not registered"),
    ({"strategy_id": None, "package": "../etc"}, "bad package"),
])
def test_sandbox_refuses(job: dict[str, Any], needle: str) -> None:
    with pytest.raises((sandbox.SandboxRefused, trial.TrialRefused), match=needle):
        sandbox.run_job(_job(**job), lambda instruments: PANEL)


def test_sandbox_never_imports_an_impure_candidate(tmp_path: Path,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    pkg = tmp_path / "app" / "strategies" / "evil"
    pkg.mkdir(parents=True)
    (pkg / "strategy.py").write_text("import os\nos.system('touch /tmp/pwned2')\n")
    monkeypatch.setattr(sandbox, "ROOT", tmp_path)
    with pytest.raises(sandbox.SandboxRefused, match="purity"):
        sandbox.run_job(_job(strategy_id=None, package="evil"), lambda instruments: PANEL)
    assert not Path("/tmp/pwned2").exists()


def test_main_refuses_when_network_is_reachable(tmp_path: Path,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    monkeypatch.setattr(sandbox, "network_reachable", lambda: True)
    monkeypatch.delenv("STRATEGY_SANDBOX_ALLOW_NETWORK", raising=False)
    (tmp_path / "job.json").write_text(json.dumps(_job()))
    code = sandbox.main(["--job", str(tmp_path / "job.json"), "--out", str(tmp_path / "out")])
    doc = json.loads((tmp_path / "out" / "result.json").read_text())
    assert code == sandbox.EXIT_REFUSED and "network" in doc["reason"]
