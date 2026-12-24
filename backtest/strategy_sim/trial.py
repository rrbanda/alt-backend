"""Pre-registered trials for Strategy SDK strategies (ADR-010 §2, "Trial runner").

A trial is fixed before code runs: a strategy, a **pass template** and its windows. Rules:

- **Templates are fixed and their floors are global.** A spec may only tighten them
  (``tightened``): a higher BIL margin, a shallower drawdown limit, a lower turnover cap, a higher
  deflated-Sharpe bar, more holdout years above BIL. Never the reverse.
- **Deflated Sharpe counts every trial ever run** (``global_trials`` reads alt-data): the more
  ideas tried, the higher the bar.
- **The holdout opens only after development passed** for the same strategy digest and template,
  enforced here (``run_holdout`` refuses otherwise).
- Development runs at base costs and must survive stress costs (2x); the holdout runs at stress.

Results are plain JSON; ``trial_record`` turns them into an alt-data ``trials/*/trial.yaml``.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

from app.strategy_sdk import Strategy
from backtest.strategy_sim.simulator import BASE_COSTS, STRESS_COSTS, Costs, Result, simulate
from backtest.swing import metrics as m
from backtest.swing.data import Panel

DEV_WINDOW = ("2017-01-03", "2023-12-29")
HOLDOUT_WINDOW = ("2024-01-02", "2026-12-18")


class TrialRefused(RuntimeError):
    """The pre-registration forbids this run (e.g. holdout before a development pass)."""


@dataclass(frozen=True)
class PassTemplate:
    template_id: str
    description: str
    cagr_margin_vs_bil: float = 0.03      # CAGR ≥ BIL + margin
    max_drawdown: float = -0.15           # drawdown no deeper than this
    max_turnover: float = 10.0            # two-way turnover per year
    min_deflated_sharpe: float = 0.95
    beat_equal_risk_blend: bool = True    # CAGR > the RSP+BIL blend with the same drawdown
    holdout_years_above_bil: int = 2      # of the holdout's calendar years
    must_survive_stress: bool = True      # dev checks also hold at 2x costs


TEMPLATES: dict[str, PassTemplate] = {
    "beat-cash-v1": PassTemplate(
        "beat-cash-v1",
        "Beat cash (BIL) by 3 points a year with max drawdown <= 15%, beat an equal-drawdown "
        "RSP+BIL blend, turnover <= 10x/yr, deflated Sharpe >= 0.95 over every trial run; "
        "holdout at 2x costs: the same return tests and >= 2 years above BIL."),
}

_TIGHTER: dict[str, int] = {   # +1: a larger value is stricter; -1: a smaller one is
    "cagr_margin_vs_bil": +1, "max_drawdown": +1, "max_turnover": -1,
    "min_deflated_sharpe": +1, "holdout_years_above_bil": +1,
}
_BOOL_ONLY_ON = ("beat_equal_risk_blend", "must_survive_stress")


def tightened(template: PassTemplate, overrides: Mapping[str, Any] | None) -> PassTemplate:
    """The template with a spec's overrides, each of which must be at least as strict."""
    if not overrides:
        return template
    changes: dict[str, Any] = {}
    for key, value in overrides.items():
        base = getattr(template, key, None)
        if key in _TIGHTER:
            if (float(value) - float(base)) * _TIGHTER[key] < 0:  # type: ignore[arg-type]
                raise TrialRefused(f"{key}={value} relaxes the template's {base}")
            changes[key] = int(value) if key == "holdout_years_above_bil" else float(value)
        elif key in _BOOL_ONLY_ON:
            if base and not value:
                raise TrialRefused(f"{key} can't be switched off")
            changes[key] = bool(value)
        else:
            raise TrialRefused(f"unknown pass-rule field {key!r}")
    return replace(template, **changes)


# ── global trial count (alt-data) ─────────────────────────────────────────────

_SHARPE_KEYS = ("sharpe_ann", "sharpe_ann_base", "sharpe")


def _dev_sharpes(results: Mapping[str, Any]) -> list[float]:
    out = []
    for window, r in results.items():
        w = str(window).lower()
        if not isinstance(r, Mapping) or "holdout" in w or "stress" in w or w.startswith("2024"):
            continue
        val = next((r[k] for k in _SHARPE_KEYS if isinstance(r.get(k), int | float)), None)
        if val is not None and not math.isnan(float(val)):
            out.append(float(val))
            continue
        out += _dev_sharpes(r)                   # nested layouts, e.g. {"base": {...}}
    return out[:1] if out else []


@dataclass(frozen=True)
class GlobalTrials:
    n_trials: int                 # every arm ever tested, plus the one about to run
    sharpe_values: tuple[float, ...]

    @property
    def sharpe_variance(self) -> float:
        return m.sample_variance(self.sharpe_values)


def _is_benchmark(arm: Mapping[str, Any]) -> bool:
    return str(arm.get("name", "")).startswith("B_") or \
        str(arm.get("change", "")).lower().startswith("benchmark")


def recorded_lab_specs(alt_data: Path) -> list[str]:
    """alt-agi lab spec ids whose trials alt-data already records (``provenance.lab_spec_id``)."""
    out = []
    for f in sorted((alt_data / "trials").glob("*/trial.yaml")):
        doc = yaml.safe_load(f.read_text()) or {}
        spec_id = (doc.get("provenance") or {}).get("lab_spec_id")
        if spec_id:
            out.append(str(spec_id))
    return sorted(set(out))


def global_trials(alt_data: Path, extra: int = 1) -> GlobalTrials:
    """Count every recorded hypothesis arm (or ``trials_counted``) and collect their
    development Sharpes. Benchmark arms (``B_*``, "benchmark ...") are not hypotheses."""
    n, sharpes = 0, []
    for f in sorted((alt_data / "trials").glob("*/trial.yaml")):
        doc = yaml.safe_load(f.read_text()) or {}
        arms = [a for a in doc.get("arms") or [] if not _is_benchmark(a)]
        n += int(doc.get("trials_counted") or len(arms) or 1)
        for arm in arms:
            sharpes += _dev_sharpes(arm.get("results") or {})
    return GlobalTrials(n + extra, tuple(sharpes))


# ── metrics ───────────────────────────────────────────────────────────────────

def turnover_per_year(res: Result) -> float:
    years = (len(res.equity) - 1) / m.TRADING_DAYS
    mean_eq = float(res.equity.mean())
    return (res.buy_notional + res.sell_notional) / mean_eq / years if years > 0 else math.nan


def summarize(res: Result, panel: Panel, start: str, end: str) -> dict[str, Any]:
    eq = res.equity
    sl = (panel.dates >= pd.Timestamp(start)) & (panel.dates <= pd.Timestamp(end))
    bench = panel.benchmark_returns.loc[sl]
    bil_eq = m.index_from_returns(bench["BIL"])
    rsp_eq = m.index_from_returns(bench["RSP"])
    dd = m.max_drawdown(eq)
    w, blend_eq = m.equal_risk_blend(bench["RSP"], bench["BIL"], dd)
    stats = m.sharpe_stats(eq.pct_change().dropna())
    return {
        "window": [start, end], "strategy_digest": res.digest,
        "costs": {"stock_side": str(res.costs.stock_side), "bil_side": str(res.costs.bil_side)},
        "final_equity": float(eq.iloc[-1]), "cagr": m.cagr(eq), "max_drawdown": dd,
        "sharpe_ann": stats["sharpe_ann"], "sharpe_stats": stats,
        "longest_drawdown_sessions": m.longest_drawdown_days(eq),
        "avg_invested_fraction": float(res.invested.mean()),
        "turnover_two_way_per_year": turnover_per_year(res),
        "closed_trades": len(res.trades), "dividends_usd": res.dividends_usd,
        "calendar_years": m.calendar_year_returns(eq),
        "bil": {"cagr": m.cagr(bil_eq), "calendar_years": m.calendar_year_returns(bil_eq)},
        "rsp": {"cagr": m.cagr(rsp_eq), "max_drawdown": m.max_drawdown(rsp_eq)},
        "equal_risk_blend": {"rsp_weight": w, "cagr": m.cagr(blend_eq)},
    }


def _return_checks(s: Mapping[str, Any], t: PassTemplate) -> dict[str, bool]:
    checks = {
        "cagr_vs_bil": s["cagr"] >= s["bil"]["cagr"] + t.cagr_margin_vs_bil,
        "max_drawdown": s["max_drawdown"] >= t.max_drawdown,
    }
    if t.beat_equal_risk_blend:
        checks["beats_equal_risk_blend"] = s["cagr"] > s["equal_risk_blend"]["cagr"]
    return checks


# ── runs ──────────────────────────────────────────────────────────────────────

def _run(panel: Panel, strategy: Strategy, costs: Costs, window: Sequence[str]) -> dict[str, Any]:
    start, end = window
    return summarize(simulate(panel, strategy, costs, start, end), panel, start, end)


def run_development(panel: Panel, strategy: Strategy, template: PassTemplate,
                    trials: GlobalTrials, base: Costs = BASE_COSTS,
                    stress: Costs = STRESS_COSTS) -> dict[str, Any]:
    b = _run(panel, strategy, base, DEV_WINDOW)
    s = _run(panel, strategy, stress, DEV_WINDOW)
    values = (*trials.sharpe_values, b["sharpe_ann"])
    dsr = m.deflated_sharpe(b["sharpe_stats"], m.sample_variance(values), trials.n_trials)
    checks = _return_checks(b, template)
    checks["turnover"] = b["turnover_two_way_per_year"] <= template.max_turnover
    checks["deflated_sharpe"] = dsr >= template.min_deflated_sharpe
    if template.must_survive_stress:
        checks.update({f"stress_{k}": v for k, v in _return_checks(s, template).items()})
    return {"step": "development", "strategy_id": strategy.manifest.strategy_id,
            "strategy_digest": strategy.manifest.digest(), "template": asdict(template),
            "n_trials": trials.n_trials, "sharpe_variance_inputs": list(values),
            "deflated_sharpe": dsr, "runs": {"base": b, "stress": s}, "checks": checks,
            "pass": all(checks.values())}


def run_holdout(panel: Panel, strategy: Strategy, template: PassTemplate,
                development: Mapping[str, Any], stress: Costs = STRESS_COSTS) -> dict[str, Any]:
    digest = strategy.manifest.digest()
    if development.get("step") != "development" or not development.get("pass"):
        raise TrialRefused("holdout refused: development did not pass (pre-registration)")
    if development.get("strategy_digest") != digest:
        raise TrialRefused(f"holdout refused: development ran digest "
                           f"{development.get('strategy_digest')}, this is {digest}")
    if development.get("template") != asdict(template):
        raise TrialRefused("holdout refused: the pass rule differs from development's")
    s = _run(panel, strategy, stress, HOLDOUT_WINDOW)
    above = sum(1 for y, r in s["calendar_years"].items()
                if r > s["bil"]["calendar_years"].get(y, 0.0))
    checks = _return_checks(s, template)
    checks["years_above_bil"] = above >= template.holdout_years_above_bil
    return {"step": "holdout", "strategy_id": strategy.manifest.strategy_id,
            "strategy_digest": digest, "template": asdict(template), "runs": {"stress": s},
            "checks": checks, "pass": all(checks.values())}


# ── alt-data record ───────────────────────────────────────────────────────────

def _brief(run: Mapping[str, Any]) -> dict[str, Any]:
    keys = ("cagr", "max_drawdown", "sharpe_ann", "turnover_two_way_per_year", "closed_trades")
    out: dict[str, Any] = {k: (round(run[k], 4) if isinstance(run[k], float) else run[k])
                           for k in keys}
    out["bil_cagr"] = round(run["bil"]["cagr"], 4)
    out["equal_risk_blend_cagr"] = round(run["equal_risk_blend"]["cagr"], 4)
    out["calendar_years"] = {str(y): round(r, 4) for y, r in run["calendar_years"].items()}
    return out


def trial_record(trial_id: str, family: str, hypothesis: str, change: str, concluded: str,
                 code_commit: str, dataset: str, development: Mapping[str, Any],
                 holdout: Mapping[str, Any] | None = None,
                 lab_spec_id: str | None = None) -> dict[str, Any]:
    """An alt-data trial record (``schemas/trial.schema.json``)."""
    t = development["template"]
    results: dict[str, Any] = {
        "development base": {**_brief(development["runs"]["base"]),
                             "deflated_sharpe": round(development["deflated_sharpe"], 4),
                             "checks": development["checks"]},
        "development stress": _brief(development["runs"]["stress"]),
    }
    if holdout is not None:
        results["holdout stress"] = {**_brief(holdout["runs"]["stress"]),
                                     "checks": holdout["checks"]}
    passed = bool(development["pass"]) and bool(holdout and holdout["pass"])
    failed_step = "development" if not development["pass"] else "holdout"
    return {
        "id": trial_id, "family": family, "source": "alt-agi", "hypothesis": hypothesis,
        "preregistered": {
            "metric": "daily net equity: CAGR, max drawdown, deflated Sharpe vs BIL and an "
                      "equal-drawdown RSP+BIL blend",
            "selection_window": "..".join(DEV_WINDOW),
            "validation_window": "..".join(HOLDOUT_WINDOW) + (
                "" if holdout is not None else " (not opened: development failed)"),
            "pass_rule": f"{t['template_id']}: {t['description']}",
            "cost_model": "15 bps per stock side, 2 bps per BIL side (base); 30 / 4 bps (stress)",
            "registered_before_run": True,
        },
        "provenance": {"dataset": dataset, "code_commit": code_commit,
                       "strategy_digest": development["strategy_digest"],
                       "lab_spec_id": lab_spec_id,
                       "engine_digest": None, "calibration": None,
                       "fidelity_suite_passed": None},
        "deflated_sharpe_inputs": {"n_trials": development["n_trials"],
                                   "values": [round(v, 4) for v in
                                              development["sharpe_variance_inputs"]]},
        "arms": [{"name": development["strategy_id"], "change": change, "results": results}],
        "trials_counted": 1,
        "verdict": "pass" if passed else "fail",
        "verdict_reason": "passed development and holdout" if passed else
        f"failed {failed_step}: " + ", ".join(
            k for k, v in (development if failed_step == "development" else holdout or {})
            .get("checks", {}).items() if not v),
        "concluded": concluded,
        "supersedes": None,
    }
