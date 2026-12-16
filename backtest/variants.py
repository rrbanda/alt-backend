"""Backtest variants: universe selection and point-in-time feature filters.

Each variant is a candidate-selection policy that plugs into ``engine.run_backtest``
through ``candidate_fn``. Everything else stays the same across arms: fills, exits,
sizing and costs. Arms therefore differ only in *which* symbols are traded.

Built-in variants:

* ``baseline``: the paper's universe. Top 20 by 09:30-09:35 RVOL over every eligible
  symbol (``universe.build_candidates``).
* ``worker_current``: the live worker's 09:25 premarket-narrowed universe,
  reconstructed point-in-time. It takes up to 20 premarket gappers (>= 2%, by gap)
  and fills to 28 stock slots by dollar ADV, then adds the SPY/QQQ floor. RVOL top 20
  is then ranked *inside* that set.
* ``baseline_no_conflicting_catalyst``: baseline, vetoing symbols whose alt-agi catalyst
  status at known_at is CONFLICTING. A missing feature passes.
* ``baseline_confirmed_catalyst``: baseline, keeping only CONFIRMED catalysts.
  A missing feature fails.
* ``baseline_pm_gap_up``: baseline, keeping only names whose premarket change is > 0.

Approximations, stated in every report:

* The worker's TradingView scan, its sector cap and alt-agi tier-1 catalyst ranking
  cannot be replayed. ``worker_current`` uses Alpaca premarket bars as the
  gap source.
* Filters veto inside the frozen top 20. They do not refill the list, which matches
  the live intelligence gate.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from backtest.features import Features, FeatureSource

ETF_FLOOR = ("SPY", "QQQ")
WORKER_STOCK_SLOTS = 28  # STREAM_SYMBOL_CAP 30 − 2 ETF floor slots
WORKER_GAP_SLOTS = 20
MDE_R = 0.05  # minimum detectable difference in mean R the report sizes for
REFERENCE_SIGMA_R = 0.5  # σ(R) behind the "≈1,600 trades per arm" rule of thumb
_Z_ALPHA = 1.959964  # two-sided 5%
_Z_POWER = 0.841621  # 80% power

Filter = Callable[[Features, str], bool]  # (features, symbol) → keep?


@dataclass
class Variant:
    name: str
    universe: str = "paper"  # "paper" | "worker_current"
    filters: list[Filter] = field(default_factory=list)
    description: str = ""
    worker_stock_slots: int = WORKER_STOCK_SLOTS
    needs_agi: bool = False  # filters read alt-agi features; meaningless without a source


# ── filters ────────────────────────────────────────────────────────────────


def exclude_catalyst_status(*statuses: str) -> Filter:
    banned = set(statuses)

    def _f(feats: Features, sym: str) -> bool:
        return feats.get(sym, {}).get("catalyst_status") not in banned

    return _f


def require_catalyst_status(*statuses: str) -> Filter:
    wanted = set(statuses)

    def _f(feats: Features, sym: str) -> bool:
        return feats.get(sym, {}).get("catalyst_status") in wanted

    return _f


def min_premarket_change(threshold: Decimal) -> Filter:
    def _f(feats: Features, sym: str) -> bool:
        v = feats.get(sym, {}).get("premarket_change_pct")
        return v is not None and Decimal(str(v)) > threshold

    return _f


def builtin_variants() -> dict[str, Variant]:
    vs = [
        Variant("baseline", "paper", [], "paper universe, top-20 RVOL"),
        Variant("worker_current", "worker_current", [],
                "09:25 premarket-narrowed universe (gap>=2% then ADV, 28 slots) + ETF floor"),
        Variant("baseline_no_conflicting_catalyst", "paper",
                [exclude_catalyst_status("CONFLICTING")],
                "baseline minus alt-agi CONFLICTING catalysts (absent passes)", needs_agi=True),
        Variant("baseline_confirmed_catalyst", "paper",
                [require_catalyst_status("CONFIRMED")],
                "baseline, alt-agi CONFIRMED catalysts only (absent fails)", needs_agi=True),
        Variant("baseline_pm_gap_up", "paper", [min_premarket_change(Decimal("0"))],
                "baseline, premarket change > 0"),
    ]
    return {v.name: v for v in vs}


# ── worker universe reconstruction ─────────────────────────────────────────


def reconstruct_worker_universe(
    features: Features,
    gap_min: Decimal = Decimal("0.02"),
    stock_slots: int = WORKER_STOCK_SLOTS,
    gap_slots: int = WORKER_GAP_SLOTS,
    price_min: Decimal = Decimal("5"),
) -> list[str]:
    """Point-in-time 09:25 universe from premarket features. Pure.

    Mirrors orb_universe.build_universe / orb_scan slot allocation: gappers first
    (>= gap_min, by gap desc, at most gap_slots), then dollar ADV for the remaining
    stock slots. ETF floor symbols are appended. Uses only prior_close, adv14 and
    premarket_change_pct (all known at 09:25).
    """
    rows = []
    for sym, f in features.items():
        if sym in ETF_FLOOR:
            continue
        pc = f.get("prior_close")
        adv = f.get("adv14")
        # Price floor on the unadjusted close when known (a later reverse split must
        # not lift a sub-$5 name over it); dollar ADV stays adjusted×adjusted = raw.
        floor_pc = f.get("prior_close_raw", pc)
        if pc is None or adv is None or floor_pc is None or Decimal(str(floor_pc)) <= price_min:
            continue
        gap = f.get("premarket_change_pct")
        rows.append((sym, Decimal(str(pc)) * Decimal(str(adv)),
                     Decimal(str(gap)) if gap is not None else None))
    gappers = sorted((r for r in rows if r[2] is not None and r[2] >= gap_min),
                     key=lambda r: (-r[2], r[0]))[:gap_slots]  # type: ignore[operator]
    picked = [r[0] for r in gappers]
    taken = set(picked)
    for sym, _, _ in sorted(rows, key=lambda r: (-r[1], r[0])):
        if len(picked) >= stock_slots:
            break
        if sym not in taken:
            picked.append(sym)
            taken.add(sym)
    return picked + list(ETF_FLOOR)


# ── candidate functions ────────────────────────────────────────────────────


def _prefilter_symbols(d: date, data_root: Path) -> list[str]:
    from backtest.cache import read_parquet  # noqa: PLC0415

    p = data_root / "prefilter" / f"{d.year}.parquet"
    if not p.exists():
        return []
    df = read_parquet(p)
    return sorted(set(df[df["date"] == d.isoformat()]["symbol"].astype(str)))


def make_candidate_fn(
    variant: Variant,
    features: FeatureSource | None,
    data_root: Path,
    log: dict[str, Any] | None = None,
) -> Callable[[date, Any], list[Any]]:
    """Return candidate_fn(d, params) for engine.run_backtest."""
    from backtest.universe import build_candidates  # noqa: PLC0415

    stats = log if log is not None else {}

    def _fn(d: date, params: Any) -> list[Any]:
        restrict: set[str] | None = None
        if variant.universe == "worker_current":
            if features is None:
                raise ValueError("worker_current needs a premarket FeatureSource")
            feats = features.features_for(d, _prefilter_symbols(d, data_root))
            restrict = set(reconstruct_worker_universe(
                feats, stock_slots=variant.worker_stock_slots))
            stats.setdefault("universe_sizes", []).append(len(restrict))
        cands = build_candidates(d, params, restrict_to=restrict)
        if variant.filters and cands:
            feats = features.features_for(d, [c.symbol for c in cands]) if features else {}
            kept = [c for c in cands if all(f(feats, c.symbol) for f in variant.filters)]
            stats["vetoed"] = stats.get("vetoed", 0) + len(cands) - len(kept)
            cands = kept
        stats["candidates"] = stats.get("candidates", 0) + len(cands)
        return cands

    return _fn


# ── statistics ─────────────────────────────────────────────────────────────


def _mean_sd(xs: Sequence[float]) -> tuple[float, float]:
    if not xs:
        return 0.0, 0.0
    m = sum(xs) / len(xs)
    if len(xs) < 2:
        return m, 0.0
    return m, math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def trades_per_arm_needed(sigma_r: float, mde_r: float = MDE_R) -> int:
    """Two-sample, two-sided α=5%, power 80%: n = 2(zα/2+zβ)²σ²/δ² per arm."""
    if sigma_r <= 0 or mde_r <= 0:
        return 0
    return math.ceil(2 * (_Z_ALPHA + _Z_POWER) ** 2 * sigma_r**2 / mde_r**2)


def welch_vs(a: Sequence[float], b: Sequence[float]) -> dict[str, float]:
    """Difference in mean R (b − a), Welch SE, z and normal-approx two-sided p."""
    ma, sa = _mean_sd(a)
    mb, sb = _mean_sd(b)
    if len(a) < 2 or len(b) < 2:
        return {"diff_r": mb - ma, "se": float("nan"), "z": float("nan"), "p": float("nan")}
    se = math.sqrt(sa**2 / len(a) + sb**2 / len(b))
    z = (mb - ma) / se if se > 0 else 0.0
    p = math.erfc(abs(z) / math.sqrt(2))
    return {"diff_r": mb - ma, "se": se, "z": z, "p": p}


@dataclass
class ArmResult:
    name: str
    description: str
    trades: int
    avg_r: float
    sd_r: float
    win_rate: float
    sharpe: float
    max_dd: float
    total_return: float
    r_values: list[float] = field(default_factory=list, repr=False)
    selection: dict[str, Any] = field(default_factory=dict)


def summarize_arm(name: str, description: str, day_results: list[Any],
                  initial_equity: Decimal, selection: dict[str, Any]) -> ArmResult:
    from backtest.metrics import compute_metrics  # noqa: PLC0415

    m = compute_metrics(day_results, initial_equity)
    rs = [float(t.r_multiple) for dr in day_results for t in dr.trades]
    mean, sd = _mean_sd(rs)
    sel = dict(selection)
    sizes = sel.pop("universe_sizes", None)
    if sizes:
        sel["avg_universe"] = round(sum(sizes) / len(sizes), 1)
    return ArmResult(name, description, m.trades, mean, sd, m.hit_ratio, m.sharpe,
                     m.max_drawdown, m.total_return, rs, sel)


def render_report(arms: list[ArmResult], meta: dict[str, Any]) -> str:
    lines = [
        "# ORB backtest variants (BAR_MODELED)",
        "",
        f"Range {meta['start']} → {meta['end']}, preset `{meta['preset']}`, "
        f"long_only={meta['long_only']}, slippage ${meta['slippage_per_share']}/share/side "
        f"(+ {meta['slippage_ticks']} tick/side), commission per preset.",
        f"Feature sources: {meta['features']}.",
        "",
    ]
    unavailable = meta.get("agi_unavailable_days") or []
    if unavailable:
        lines += [
            f"> **WARNING: alt-agi unavailable on {len(unavailable)} day(s)** "
            f"({', '.join(unavailable[:10])}{' …' if len(unavailable) > 10 else ''}). "
            "Catalyst variants read those days as 'no catalyst'; their results are biased.",
            "",
        ]
    lines += [
        "| Variant | Trades | Avg R | σ(R) | Win rate | Sharpe | Max DD | Return |"
        " Δ avg R vs first | p (Welch) |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    ref = arms[0] if arms else None
    for a in arms:
        if ref is None or a is ref:
            delta, p = "—", "—"
        else:
            w = welch_vs(ref.r_values, a.r_values)
            delta = f"{w['diff_r']:+.3f}"
            p = "n/a" if math.isnan(w["p"]) else f"{w['p']:.3f}"
        lines.append(
            f"| {a.name} | {a.trades} | {a.avg_r:.3f} | {a.sd_r:.2f} | {a.win_rate:.1%} | "
            f"{a.sharpe:.2f} | {a.max_dd:.1%} | {a.total_return:.1%} | {delta} | {p} |"
        )
    pooled = [r for a in arms for r in a.r_values]
    _, sd = _mean_sd(pooled)
    lines += [
        "",
        "## Significance",
        "",
        f"Detecting a {MDE_R}R difference in mean R between two arms (two-sided α=5%, "
        f"80% power) needs n = 2(1.96+0.84)²σ²/δ² trades **per arm**: "
        f"≈{trades_per_arm_needed(REFERENCE_SIGMA_R):,} at σ(R)={REFERENCE_SIGMA_R}. "
        f"At the observed pooled σ(R)={sd:.2f}, it needs ≈{trades_per_arm_needed(sd):,}. "
        "Arms with fewer trades are directional evidence only. Arms share days and many "
        "symbols, so they are positively correlated. Welch p-values treat them as "
        "independent, which is conservative for the difference.",
        "",
        "## Selection stats",
        "",
    ]
    for a in arms:
        lines.append(f"- `{a.name}`: {a.description}. {json.dumps(a.selection, default=str)}")
    lines += [
        "",
        "## Caveats",
        "",
        "- BAR_MODELED fills: stop entry at the OR boundary, 1-minute bars, and no queue "
        "position modelling. The paper models commission only; slippage here is extra.",
        "- `worker_current` reconstructs the 09:25 universe from Alpaca premarket bars. "
        "The live TradingView scan, sector cap and alt-agi catalyst ranking are not "
        "replayed.",
        "- alt-agi features exist only from the service's first day (`--agi-from`). "
        "Before that they are absent, not negative.",
    ]
    return "\n".join(lines) + "\n"


def run_variants(
    base_cfg: Any,  # RunConfig
    variants: list[Variant],
    output_root: Path,
    features: FeatureSource | None,
    data_root: Path,
) -> list[ArmResult]:
    from backtest.engine import run_backtest  # noqa: PLC0415
    from backtest.report import write_config_json  # noqa: PLC0415

    arms: list[ArmResult] = []
    for v in variants:
        out = output_root / v.name
        out.mkdir(parents=True, exist_ok=True)
        cfg = replace(base_cfg, name=f"{base_cfg.name}-{v.name}")
        write_config_json(cfg, out)
        sel: dict[str, Any] = {}
        days = run_backtest(cfg, out, candidate_fn=make_candidate_fn(v, features, data_root, sel))
        arms.append(summarize_arm(v.name, v.description, days, cfg.initial_equity, sel))
    return arms
