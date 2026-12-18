"""Markdown and CSV report generation for the backtest.

Spec §5.7, §7.4. Writes:
  <output_dir>/trades.csv       (written incrementally by engine.py)
  <output_dir>/rejections.csv   (written incrementally by engine.py)
  <output_dir>/report.md        (this module)
  <output_dir>/config.json

All reports state BAR_MODELED prominently.
"""

from __future__ import annotations

import csv
import json
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from backtest.config import RunConfig, config_hash
from backtest.metrics import Metrics


def write_config_json(config: RunConfig, output_dir: Path) -> None:
    """Write config.json with all fields and its SHA-256 hash."""

    def _default(obj: Any) -> Any:
        from datetime import date  # noqa: PLC0415
        from decimal import Decimal  # noqa: PLC0415
        if isinstance(obj, Decimal):
            return str(obj)
        if isinstance(obj, date):
            return obj.isoformat()
        raise TypeError(f"not serializable: {type(obj)}")

    data = asdict(config)
    data["config_hash"] = config_hash(config)
    path = output_dir / "config.json"
    path.write_text(json.dumps(data, indent=2, default=_default), encoding="utf-8")


def write_trades_csv(trades: list[Any], path: Path) -> None:
    """Write trades to CSV (if not already written by engine incrementally)."""
    if not trades:
        path.write_text("", encoding="utf-8")
        return
    fields = [f for f in vars(trades[0]) if not f.startswith("_")]
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for t in trades:
            w.writerow({f: getattr(t, f) for f in fields})


def write_rejections_csv(rejections: list[Any], path: Path) -> None:
    """Write rejections to CSV."""
    if not rejections:
        path.write_text("date,symbol,time,reason\n", encoding="utf-8")
        return
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["date", "symbol", "time", "reason"])
        w.writeheader()
        for r in rejections:
            w.writerow({"date": r.date, "symbol": r.symbol, "time": r.time, "reason": r.reason})


def _metrics_lines(metrics: Metrics) -> list[str]:
    """Performance metrics table."""
    lines: list[str] = []
    # Metrics table
    lines.append("## Performance Metrics")
    lines.append("")
    lines.append("| Metric | Value |")
    lines.append("|--------|-------|")
    lines.append(f"| Trades | {metrics.trades} |")
    lines.append(f"| Trades/day | {metrics.trades_per_day:.2f} |")
    lines.append(f"| Hit ratio | {metrics.hit_ratio:.1%} |")
    lines.append(f"| Avg win (R) | {metrics.avg_win_r:.3f} |")
    lines.append(f"| Avg loss (R) | {metrics.avg_loss_r:.3f} |")
    lines.append(f"| Expectancy (R/trade) | {metrics.expectancy_r:.3f} |")
    lines.append(f"| Profit factor | {metrics.profit_factor:.2f} |")
    lines.append(f"| Total return | {metrics.total_return:.2%} |")
    lines.append(f"| CAGR | {metrics.cagr:.2%} |")
    lines.append(f"| Ann. volatility | {metrics.ann_volatility:.2%} |")
    lines.append(f"| Sharpe (rf=0) | {metrics.sharpe:.2f} |")
    lines.append(f"| Sortino | {metrics.sortino:.2f} |")
    lines.append(f"| Max drawdown | {metrics.max_drawdown:.2%} |")
    lines.append(f"| Max DD duration | {metrics.max_dd_duration_days} days |")
    lines.append(f"| Best day | {metrics.best_day:.2%} |")
    lines.append(f"| Worst day | {metrics.worst_day:.2%} |")
    lines.append(f"| % days traded | {metrics.pct_days_traded:.1%} |")
    lines.append(f"| Long trades | {metrics.long_trades} |")
    lines.append(f"| Short trades | {metrics.short_trades} |")
    lines.append(f"| Total commission | ${metrics.total_commission:.2f} |")
    lines.append(f"| Total fees | ${metrics.total_fees:.2f} |")
    lines.append(f"| Total slippage | ${metrics.total_slippage:.2f} |")
    lines.append("")

    return lines


def _by_year_lines(metrics: Metrics) -> list[str]:
    """By-year table (empty without yearly data)."""
    lines: list[str] = []
    # Yearly table
    if metrics.by_year:
        lines.append("## By Year")
        lines.append("")
        lines.append("| Year | Trades | Return | Sharpe |")
        lines.append("|------|--------|--------|--------|")
        for yr in sorted(metrics.by_year):
            yr_data = metrics.by_year[yr]
            lines.append(
                f"| {yr} | {yr_data['trades']} | "
                f"{yr_data['return']:.2%} | {yr_data['sharpe']:.2f} |"
            )
        lines.append("")

    return lines


def _paper_comparison_lines(metrics: Metrics, paper_comparison: dict[str, Any] | None) -> list[str]:
    """Comparison vs the paper's published figures."""
    lines: list[str] = []
    # Paper comparison
    if paper_comparison:
        lines.append("## Comparison vs Paper (Zarattini et al. 2024)")
        lines.append("")
        lines.append("| Metric | Paper | This Run | Within Band? |")
        lines.append("|--------|-------|----------|--------------|")
        paper_sharpe = paper_comparison.get("sharpe")
        paper_hit = paper_comparison.get("hit_ratio")
        paper_exp = paper_comparison.get("expectancy_r")
        if paper_sharpe is not None:
            lo, hi = 0.6 * paper_sharpe, 1.4 * paper_sharpe
            within = "✓" if lo <= metrics.sharpe <= hi else "✗"
            lines.append(
                f"| Sharpe | {paper_sharpe:.2f} | {metrics.sharpe:.2f} | {within} (±40%) |"
            )
        if paper_hit is not None:
            within = "✓" if abs(metrics.hit_ratio - paper_hit) <= 0.05 else "✗"
            lines.append(
                f"| Hit ratio | {paper_hit:.1%} | {metrics.hit_ratio:.1%}"
                f" | {within} (±5pp) |"
            )
        if paper_exp is not None:
            same_sign = (metrics.expectancy_r > 0) == (paper_exp > 0)
            within = "✓" if abs(metrics.expectancy_r - paper_exp) <= 0.04 and same_sign else "✗"
            lines.append(
                f"| Expectancy R | {paper_exp:.3f} | {metrics.expectancy_r:.3f}"
                f" | {within} (±0.04R, same sign) |"
            )
        lines.append("")

    return lines


def _trade_breakdown_lines(day_results: list[Any]) -> list[str]:
    """Exit reasons, binding constraints and same-bar ambiguity."""
    lines: list[str] = []
    # Exit reason counts
    all_trades = [t for dr in day_results for t in dr.trades]
    if all_trades:
        exit_counts: dict[str, int] = {}
        for t in all_trades:
            exit_counts[t.exit_reason] = exit_counts.get(t.exit_reason, 0) + 1
        lines.append("## Exit Reasons")
        lines.append("")
        lines.append("| Reason | Count | % |")
        lines.append("|--------|-------|---|")
        total_t = len(all_trades)
        for reason, cnt in sorted(exit_counts.items(), key=lambda x: -x[1]):
            lines.append(f"| {reason} | {cnt} | {cnt/total_t:.1%} |")
        lines.append("")

        # Binding constraint counts
        bc_counts: dict[str, int] = {}
        for t in all_trades:
            bc_counts[t.binding_constraint] = bc_counts.get(t.binding_constraint, 0) + 1
        lines.append("## Binding Constraints")
        lines.append("")
        lines.append("| Constraint | Count | % |")
        lines.append("|-----------|-------|---|")
        for bc, cnt in sorted(bc_counts.items(), key=lambda x: -x[1]):
            lines.append(f"| {bc} | {cnt} | {cnt/total_t:.1%} |")
        lines.append("")

        # Same-bar ambiguity count
        ambig = sum(1 for t in all_trades if t.same_bar_ambiguity)
        lines.append(
            f"**Same-bar stop/target ambiguity count:** {ambig}"
            f" ({ambig/total_t:.1%} of trades)  "
        )
        lines.append(
            "_(Conservative: stop wins when both trigger in the same 1-min bar.)_"
        )
        lines.append("")

    return lines


def _limitations_lines() -> list[str]:
    """Known limitations of the bar model."""
    lines: list[str] = []
    # Known limitations
    lines.append("## Known Limitations (BAR_MODELED)")
    lines.append("")
    lines.append(
        "- Simulated from 1-minute bars; intrabar order of high/low unknown"
        " — resolved conservatively."
    )
    lines.append(
        "- No order-book, queue, halt, LULD, short-borrow, or market-impact modelling."
    )
    lines.append(
        "- Limit-order fills assume no queue position and no adverse selection."
    )
    lines.append("- Stop fills assume liquidity at the bar open on gaps.")
    lines.append(
        "- Production entry approximated at 1-minute resolution"
        " (live system uses IEX trades/quotes)."
    )
    lines.append(
        "- Production's live universe (TradingView pre-market scan)"
        " cannot be reproduced historically."
    )
    lines.append(
        "- Past performance does not establish future edge;"
        " published intraday edges tend to decay."
    )
    lines.append("")

    return lines

def write_report(
    config: RunConfig,
    metrics: Metrics,
    day_results: list[Any],
    output_dir: Path,
    paper_comparison: dict[str, Any] | None = None,
) -> None:
    """Write report.md. Labels all results BAR_MODELED."""
    lines: list[str] = []
    now_iso = datetime.now(UTC).isoformat()
    h = config_hash(config)

    lines.append("# ALT-ORB Backtest Report")
    lines.append("")
    lines.append(f"**Config:** `{config.name}`  ")
    lines.append(f"**Config hash:** `{h}`  ")
    lines.append(f"**Period:** {config.start} → {config.end}  ")
    lines.append(f"**Generated:** {now_iso}  ")
    lines.append("")
    lines.append("> **BAR_MODELED** — All results are simulated from 1-minute OHLCV bars,")
    lines.append("> not actual broker fills. See known limitations at end of this report.")
    lines.append("")

    lines += _metrics_lines(metrics)
    lines += _by_year_lines(metrics)
    lines += _paper_comparison_lines(metrics, paper_comparison)
    lines += _trade_breakdown_lines(day_results)
    lines += _limitations_lines()

    output_dir.mkdir(parents=True, exist_ok=True)
    report_path = output_dir / "report.md"
    report_path.write_text("\n".join(lines), encoding="utf-8")
    logger.info("Report written to %s", report_path)


import logging  # noqa: E402

logger = logging.getLogger(__name__)
