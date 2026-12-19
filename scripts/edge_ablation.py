"""Strategy ablation: one change per arm against the corrected production baseline.

Every arm runs on the same data, costs (Alpaca: no commission) and fixed equity
(``compounding=False``) so arms compare in R, and each calendar year runs as an
independent process. Choose on 2016-2019, confirm on 2020-2023 (see ``summarize``).

    python scripts/edge_ablation.py run  [--arms A,B] [--workers 12]
    python scripts/edge_ablation.py summarize

All results are BAR_MODELED (1-minute bars), not broker fills.
"""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "backtest_runs" / "ablation"
YEARS = list(range(2016, 2024))
DATA_END = date(2023, 2, 28)
IN_SAMPLE = range(2016, 2020)

_STOP_ENTRY: dict[str, Any] = {"entry_mode": "stop_at_or"}
_ATR_STOP: dict[str, Any] = {**_STOP_ENTRY, "stop_mode": "atr_fraction"}
_SHORTS: dict[str, Any] = {**_ATR_STOP, "allow_short": True}
_RISK_SIZING: dict[str, Any] = {"max_symbol_notional_pct": None, "max_leverage": Decimal("4")}

# arm -> (preset, StrategyParams overrides, description)
ARMS: dict[str, tuple[str, dict[str, Any], str]] = {
    "A0_baseline": ("production", {}, "corrected production rules (live today)"),
    "A1_no_rs_filter": ("production", {"rs_filter": False}, "drop the relative-strength gate"),
    "A2_top5": ("production", {"top_n": 5}, "trade only the top 5 by RVOL"),
    "A3_no_bear_cut": ("production", {"bear_regime_reduction": False},
                       "no bear-regime size cut"),
    "B0_stop_entry": ("production", _STOP_ENTRY,
                      "stop order at the OR high, no confirm/pullback limit"),
    "B1_stop_entry_atr_stop": ("production", _ATR_STOP, "B0 + stop 0.10 ATR from entry"),
    "B2_both_sides": ("production", _SHORTS, "B1 + shorts on bearish opening ranges"),
    "B3_both_sides_risk_sized": ("production", {**_SHORTS, **_RISK_SIZING},
                                 "B2 + risk sizing (no 10% notional cap, 4x gross)"),
    "B4_both_sides_top5": ("production", {**_SHORTS, "top_n": 5}, "B2 + top 5 by RVOL"),
    "P0_paper": ("paper", {}, "Zarattini replication (both sides, 1% risk, 4x)"),
    # Round 2: one change each on top of B0 (the only round-1 arm positive in both periods).
    # 0.10 ATR stops are not measurable on 1-minute bars (36% exit inside the entry bar,
    # resolved stop-first), so wider ATR fractions are tested instead.
    "C0_B0_shorts": ("production", {**_STOP_ENTRY, "allow_short": True},
                     "B0 + shorts (stop at the OR high)"),
    "C1_B0_top5": ("production", {**_STOP_ENTRY, "top_n": 5}, "B0 + top 5 by RVOL"),
    "C2_B0_atr025": ("production", {**_STOP_ENTRY, "stop_mode": "atr_fraction",
                                    "stop_atr_fraction": Decimal("0.25")},
                     "B0 + stop 0.25 ATR from entry"),
    "C3_B0_atr050": ("production", {**_STOP_ENTRY, "stop_mode": "atr_fraction",
                                    "stop_atr_fraction": Decimal("0.50")},
                     "B0 + stop 0.50 ATR from entry"),
    "C4_B0_risk_sized": ("production", {**_STOP_ENTRY, **_RISK_SIZING},
                         "B0 + risk sizing (no 10% notional cap, 4x gross)"),
    "C5_B0_no_bear_cut": ("production", {**_STOP_ENTRY, "bear_regime_reduction": False},
                          "B0 without the bear-regime size cut"),
    "C6_B0_no_range_filter": ("production", {**_STOP_ENTRY, "range_filter": False},
                              "B0 without the OR-range validity filter"),
    "C7_B0_no_macro_blackout": ("production", {**_STOP_ENTRY, "macro_blackout": False},
                                "B0 trading macro-event days too"),
    "C8_B0_no_etf_floor": ("production", {**_STOP_ENTRY, "include_etf_floor": False},
                           "B0 without the SPY/QQQ floor"),
    # Slippage stress on B0: a breakout stop order fills into momentum; 1 tick is optimistic.
    "S1_B0_slip3ticks": ("production", _STOP_ENTRY, "B0, 3 ticks slippage per side"),
    "S2_B0_slip5bps": ("production", _STOP_ENTRY, "B0, 1 tick + 5 bps per side"),
    "S3_B0_slip10bps": ("production", _STOP_ENTRY, "B0, 1 tick + 10 bps per side"),
}

# arm -> CostModel overrides applied on top of ALPACA_COSTS
COSTS: dict[str, dict[str, Any]] = {
    "S1_B0_slip3ticks": {"slippage_ticks_entry": 3, "slippage_ticks_exit": 3},
    "S2_B0_slip5bps": {"slippage_bps_extra": Decimal("5")},
    "S3_B0_slip10bps": {"slippage_bps_extra": Decimal("10")},
}


def _config(arm: str, year: int) -> Any:
    from backtest.config import ALPACA_COSTS, paper, production

    preset, overrides, _ = ARMS[arm]
    start, end = date(year, 1, 1), min(date(year, 12, 31), DATA_END)
    base = (production if preset == "production" else paper)(
        name=f"{arm}-{year}", start=start, end=end
    )
    return replace(base, compounding=False, costs=replace(ALPACA_COSTS, **COSTS.get(arm, {})),
                   params=replace(base.params, **overrides))


def _run_one(arm: str, year: int) -> str:
    import logging

    logging.basicConfig(level=logging.WARNING)
    from backtest.engine import run_backtest

    out = OUT / arm / str(year)
    if (out / "DONE").exists():
        return f"{arm} {year} cached"
    run_backtest(_config(arm, year), out)
    (out / "DONE").write_text("ok\n")
    return f"{arm} {year} done"


def run(arms: list[str], workers: int) -> None:
    jobs = [(a, y) for a in arms for y in YEARS]
    with ProcessPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(_run_one, a, y): (a, y) for a, y in jobs}
        for f in as_completed(futs):
            try:
                print(f.result(), flush=True)
            except Exception as exc:  # noqa: BLE001 — report and keep the other arms running
                print(f"FAILED {futs[f]}: {exc!r}", flush=True)


def _arm_trades(arm: str) -> Any:
    import pandas as pd

    frames = [pd.read_csv(p) for p in sorted((OUT / arm).glob("*/trades.csv"))
              if (p.parent / "DONE").exists() and p.stat().st_size > 0]
    frames = [f for f in frames if len(f)]
    if not frames:
        return None
    t = pd.concat(frames, ignore_index=True)
    risk = (t.entry_price - t.stop_initial).abs() * t.qty
    t = t[risk > 0].copy()
    t["R"] = t.net_pnl / risk[risk > 0]
    t["year"] = t.date.str[:4].astype(int)
    return t


def _stats(t: Any) -> dict[str, Any]:
    import math

    if t is None or not len(t):
        return {"n": 0}
    daily = t.groupby("date").R.sum()
    t_day = daily.mean() / daily.std() * math.sqrt(len(daily)) if len(daily) > 2 else float("nan")
    wins, losses = t.net_pnl[t.net_pnl > 0].sum(), -t.net_pnl[t.net_pnl < 0].sum()
    return {"n": len(t), "years": t.year.nunique(), "hit": (t.R > 0).mean(), "R": t.R.mean(),
            "t_day": t_day, "pf": wins / losses if losses else float("inf"),
            "pnl": t.net_pnl.sum(), "short": (t.side == "short").mean()}


def summarize() -> None:
    import pandas as pd

    rows = []
    for arm in ARMS:
        t = _arm_trades(arm)
        for label, part in (("IS 16-19", None if t is None else t[t.year.isin(IN_SAMPLE)]),
                            ("OOS 20-23", None if t is None else t[~t.year.isin(IN_SAMPLE)])):
            rows.append({"arm": arm, "period": label, **_stats(part)})
    df = pd.DataFrame(rows).set_index(["arm", "period"])
    pd.set_option("display.width", 200)
    pd.set_option("display.float_format", "{:.3f}".format)
    print(df.to_string())
    print("\nR = net P&L / (|fill - initial stop| x qty); t_day = t-stat of daily summed R; "
          "fixed $100k equity, Alpaca costs, BAR_MODELED.")
    for arm, (_, _, desc) in ARMS.items():
        print(f"  {arm}: {desc}")


def main() -> int:
    sys.path.insert(0, str(ROOT))
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--arms", default=",".join(ARMS))
    r.add_argument("--workers", type=int, default=12)
    sub.add_parser("summarize")
    a = ap.parse_args()
    if a.cmd == "run":
        arms = [x for x in a.arms.split(",") if x]
        unknown = set(arms) - set(ARMS)
        if unknown:
            ap.error(f"unknown arms: {sorted(unknown)}")
        run(arms, a.workers)
    else:
        summarize()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
