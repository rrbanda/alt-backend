#!/usr/bin/env python3
"""Run the pre-registered ALT-SWING-01 trial (alt-data PR-2026-12-23-swing-relative-strength).

    python scripts/swing_trial.py panel     # build the panel; list supplement tickers to review
    python scripts/swing_trial.py dev       # development 2017-01-03..2023-12-29, S1 + S2
    python scripts/swing_trial.py holdout   # 2024-01-02..2026-12-18. Refused unless a variant
                                            # passed development (results/dev.json)

Writes JSON results to ``$SWING_DATA_DIR/results`` (default
``~/.altoguarda/research/swing_v4``).

The pass rules are exactly the pre-registration's. This script only computes and reports
them; any decision to build is taken from them, never by re-tuning.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sys
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.swing.rules import VARIANTS, SwingRules  # noqa: E402
from backtest.swing import metrics as m  # noqa: E402
from backtest.swing.data import Panel, build_panel  # noqa: E402
from backtest.swing.simulator import (  # noqa: E402
    BASE_COSTS,
    STRESS_COSTS,
    Costs,
    Result,
    review_rows,
    simulate,
)

logger = logging.getLogger("swing_trial")

BASE = Path(os.environ.get("SWING_BASE_DATA", "~/.altoguarda/research/holdout_data")).expanduser()
OUT = Path(os.environ.get("SWING_DATA_DIR", "~/.altoguarda/research/swing_v4")).expanduser()
ALT_DATA = Path(os.environ.get("ALT_DATA_DIR", "~/workspace/alt-data")).expanduser()

WINDOWS = {"dev": ("2017-01-03", "2023-12-29"), "holdout": ("2024-01-02", "2026-12-18")}
N_TRIALS = 12
CAGR_MARGIN = 0.03
MAX_DD = -0.15
MAX_TURNOVER = 10.0
MIN_DSR = 0.95
# Recorded development base-cost Sharpe of the other daily-bar variants (Amendment 1).
OTHER_VARIANTS = {
    "T-2026-12-21-weekly-largecap-reversal": ("R1-L", "R1-LS", "R2-L", "R2-LS"),
    "T-2026-12-21-etf-trend-voltarget": ("T1", "T2"),
}


def other_dev_sharpes() -> list[float]:
    out = []
    for trial, arms in OTHER_VARIANTS.items():
        doc = yaml.safe_load((ALT_DATA / "trials" / trial / "trial.yaml").read_text())
        by_name = {a["name"]: a for a in doc["arms"]}
        for arm in arms:
            results = by_name[arm]["results"]
            dev_key = next(k for k in results if "development" in k)
            out.append(float(results[dev_key]["sharpe_ann_base"]))
    return out


def _window_series(panel: Panel, start: str, end: str) -> tuple[pd.DataFrame, pd.Series, set[int]]:
    sl = (panel.dates >= pd.Timestamp(start)) & (panel.dates <= pd.Timestamp(end))
    bench = panel.benchmark_returns.loc[sl]
    spy_close = pd.Series(panel.spy_close, index=panel.dates)
    first = int(sl.argmax())
    reviews = {r - first for r in review_rows(panel.dates) if sl[r]}
    return bench, spy_close, reviews


def summarize(result: Result, panel: Panel, start: str, end: str) -> dict[str, Any]:
    eq = result.equity
    bench, spy_close, reviews = _window_series(panel, start, end)
    bil_eq = m.index_from_returns(bench["BIL"])
    rsp_eq = m.index_from_returns(bench["RSP"])
    spy_eq = m.index_from_returns(bench["SPY"])
    dd = m.max_drawdown(eq)
    w, blend_eq = m.equal_risk_blend(bench["RSP"], bench["BIL"], dd)
    gate = m.regime_only(bench["SPY"], spy_close.loc[bench.index], bench["BIL"], reviews)
    stats = m.sharpe_stats(eq.pct_change().dropna())
    return {
        "variant": result.rules.name, "rules_digest": result.rules.digest(),
        "costs": {"stock_side": str(result.costs.stock_side), "bil_side": str(result.costs.bil_side)},
        "window": [start, end], "final_equity": float(eq.iloc[-1]),
        "cagr": m.cagr(eq), "max_drawdown": dd, "sharpe_ann": stats["sharpe_ann"],
        "longest_drawdown_sessions": m.longest_drawdown_days(eq),
        "time_in_market": float((result.invested > 0).mean()),
        "avg_invested_fraction": float(result.invested.mean()),
        "calendar_years": m.calendar_year_returns(eq),
        "bil": {"cagr": m.cagr(bil_eq), "calendar_years": m.calendar_year_returns(bil_eq)},
        "rsp": {"cagr": m.cagr(rsp_eq), "max_drawdown": m.max_drawdown(rsp_eq)},
        "spy": {"cagr": m.cagr(spy_eq), "max_drawdown": m.max_drawdown(spy_eq)},
        "equal_risk_blend": {"rsp_weight": w, "cagr": m.cagr(blend_eq),
                             "max_drawdown": m.max_drawdown(blend_eq)},
        "regime_only_spy_bil": {"cagr": m.cagr(gate), "max_drawdown": m.max_drawdown(gate)},
        "sharpe_stats": stats,
        "trades": m.trade_stats(result),
    }


def _run(panel: Panel, rules: SwingRules, costs: Costs, window: str) -> dict[str, Any]:
    start, end = WINDOWS[window]
    logger.info("run %s %s costs=%s", window, rules.name, costs.stock_side)
    res = simulate(panel, rules, costs, start, end)
    return summarize(res, panel, start, end)


def dev(panel: Panel) -> dict[str, Any]:
    runs = {r.name: {"base": _run(panel, r, BASE_COSTS, "dev"),
                     "stress": _run(panel, r, STRESS_COSTS, "dev")} for r in VARIANTS}
    sharpes = [runs[r.name]["base"]["sharpe_ann"] for r in VARIANTS] + other_dev_sharpes()
    var = m.sample_variance(sharpes)
    verdicts = {}
    for r in VARIANTS:
        b = runs[r.name]["base"]
        dsr = m.deflated_sharpe(b["sharpe_stats"], var, N_TRIALS)
        checks = {
            "cagr_vs_bil": b["cagr"] >= b["bil"]["cagr"] + CAGR_MARGIN,
            "max_drawdown": b["max_drawdown"] >= MAX_DD,
            "beats_equal_risk_blend": b["cagr"] > b["equal_risk_blend"]["cagr"],
            "turnover": b["trades"].get("turnover_two_way_per_year", math.inf) <= MAX_TURNOVER,
            "deflated_sharpe": dsr >= MIN_DSR,
        }
        verdicts[r.name] = {"deflated_sharpe": dsr, "checks": checks, "pass": all(checks.values())}
    return {"window": "dev", "sharpe_variance_inputs": sharpes, "sharpe_ann_variance": var,
            "n_trials": N_TRIALS, "runs": runs, "verdicts": verdicts}


def holdout(panel: Panel) -> dict[str, Any]:
    dev_doc = json.loads((OUT / "results" / "dev.json").read_text())
    passed = [r for r in VARIANTS if dev_doc["verdicts"][r.name]["pass"]]
    if not passed:
        raise SystemExit("holdout refused: no variant passed development (pre-registration)")
    runs, verdicts = {}, {}
    for r in passed:
        s = _run(panel, r, STRESS_COSTS, "holdout")
        years = s["calendar_years"]
        above = sum(1 for y, ret in years.items() if ret > s["bil"]["calendar_years"].get(y, 0.0))
        checks = {
            "cagr_vs_bil": s["cagr"] >= s["bil"]["cagr"] + CAGR_MARGIN,
            "max_drawdown": s["max_drawdown"] >= MAX_DD,
            "beats_equal_risk_blend": s["cagr"] > s["equal_risk_blend"]["cagr"],
            "years_above_bil": above >= 2,
        }
        runs[r.name] = {"stress": s}
        verdicts[r.name] = {"checks": checks, "pass": all(checks.values())}
    return {"window": "holdout", "runs": runs, "verdicts": verdicts}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=["panel", "dev", "holdout"])
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    (OUT / "results").mkdir(parents=True, exist_ok=True)
    panel = build_panel(BASE, OUT, VARIANTS[0])
    if args.step == "panel":
        (OUT / "panel_symbols.json").write_text(json.dumps(panel.symbols))
        (OUT / "results" / "panel_report.json").write_text(json.dumps(panel.report, indent=1))
        return 0
    doc = dev(panel) if args.step == "dev" else holdout(panel)
    doc["panel_report"] = {k: (len(v) if isinstance(v, list) else v)
                           for k, v in panel.report.items()}
    path = OUT / "results" / f"{args.step}.json"
    path.write_text(json.dumps(doc, indent=1, default=str))
    logger.info("wrote %s: %s", path, {k: v["pass"] for k, v in doc["verdicts"].items()})
    return 0


if __name__ == "__main__":
    sys.exit(main())
