"""Fidelity suite: invariants every backtest run must satisfy before its results count.

The 2026-12-19 deep dive found three engine defects by hand (alt-data F-0002): R on planned
risk, shorts never sized, and a rank-order look-ahead that let the portfolio-risk cap never
bind. Each class leaves a fingerprint in the run's own output. These checks look for those
fingerprints on every run, so a defect fails the run instead of producing a confident,
wrong result. Pure: reads TradeRecords and RejectionRecords, never market data.

``check_run`` returns a report. ``run_backtest`` writes it to ``fidelity.json`` and logs a
failure; consumers (summaries, the experiment runner, alt-data trials) must treat a failed
run as invalid.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
R_TOLERANCE = 1e-3            # |reported R - recomputed R|
RISK_CAP_SLACK = Decimal("1.001")  # rounding only: the checked risk is a lower bound
MAX_RSHARE_NONPOSITIVE_SHARE = 0.01  # sizing-sign canary
MAX_EXAMPLES = 5


@dataclass
class FidelityReport:
    passed: bool = True
    trades_checked: int = 0
    violations: dict[str, int] = field(default_factory=dict)
    examples: dict[str, list[str]] = field(default_factory=dict)

    def add(self, check: str, example: str) -> None:
        self.passed = False
        self.violations[check] = self.violations.get(check, 0) + 1
        ex = self.examples.setdefault(check, [])
        if len(ex) < MAX_EXAMPLES:
            ex.append(example)

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, sort_keys=True)


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _gapped_through_stop(tr: Any, entry: Decimal) -> bool:
    """The entry filled beyond its own stop (price gapped through both levels between bars)
    and the stop fired in the entry bar at no better than the fill.

    That is a real market outcome, not a misplaced stop: live, the OTO stop leg is already
    through the market and triggers at once (2020-03-16 NCLH: confirmed above 10.50, next
    bar opened 10.28 below the 10.40 stop, out at 10.27).
    """
    if getattr(tr, "exit_reason", None) != "STOP" or tr.exit_time != tr.entry_time:
        return False
    try:
        exit_px = Decimal(tr.exit_price)
    except (AttributeError, InvalidOperation, TypeError):
        return False
    return exit_px <= entry if tr.side == "long" else exit_px >= entry


def _check_trade(tr: Any, rep: FidelityReport) -> None:
    entry, stop = Decimal(tr.entry_price), Decimal(tr.stop_initial)
    qty = int(tr.qty)
    label = f"{tr.date} {tr.symbol} {tr.side}"
    wrong_side = (tr.side == "long" and not stop < entry) or (
        tr.side == "short" and not stop > entry)
    if wrong_side and not _gapped_through_stop(tr, entry):
        op = ">=" if tr.side == "long" else "<="
        rep.add("stop_on_losing_side", f"{label}: {tr.side} stop {stop} {op} entry {entry}")
    risk = abs(entry - stop) * qty
    if risk > 0:
        r_actual = float(Decimal(tr.net_pnl) / risk)
        if abs(float(tr.r_multiple) - r_actual) > R_TOLERANCE:
            rep.add("r_multiple_is_actual_risk",
                    f"{label}: reported {tr.r_multiple} vs actual {r_actual:.4f}")
    entry_ts, exit_ts = _ts(tr.entry_time), _ts(tr.exit_time)
    if exit_ts < entry_ts:
        rep.add("exit_not_before_entry", f"{label}: exit {tr.exit_time} < entry {tr.entry_time}")
    et = entry_ts.astimezone(ET)
    if (et.hour, et.minute) < (9, 35):
        rep.add("entry_after_opening_range", f"{label}: entry {et:%H:%M} ET")


def _check_portfolio_risk(config: Any, day_trades: list[Any], rep: FidelityReport) -> None:
    """At no instant may the summed risk of open positions exceed the portfolio cap."""
    cap_pct = config.params.max_portfolio_risk
    if cap_pct is None or not day_trades:
        return
    equity = (Decimal(day_trades[0].equity_before) if config.compounding
              else Decimal(config.initial_equity))
    cap = Decimal(cap_pct) * equity * RISK_CAP_SLACK
    events: list[tuple[datetime, int, Decimal]] = []
    for tr in day_trades:
        # Sizing charged the cap with *planned* risk; a stop entry that gaps through its
        # level fills above plan. Use a lower bound of the planned risk (the smaller of the
        # actual risk and the risk from the opening-range boundary), so a flagged breach is
        # a real one, never a gap artefact.
        stop, qty = Decimal(tr.stop_initial), int(tr.qty)
        boundary = Decimal(tr.or_high) if tr.side == "long" else Decimal(tr.or_low)
        risk = min(abs(Decimal(tr.entry_price) - stop), abs(boundary - stop)) * qty
        # exits sort before entries at the same instant only when strictly earlier
        events.append((_ts(tr.entry_time), 1, risk))
        events.append((_ts(tr.exit_time), 0, -risk))
    open_risk = Decimal("0")
    for ts, _, delta in sorted(events):
        open_risk += delta
        if open_risk > cap:
            rep.add("portfolio_risk_cap", f"{day_trades[0].date} {ts:%H:%M}Z open risk "
                    f"{open_risk:.2f} > cap {cap:.2f}")
            return


def _check_sizing_canary(rejections: list[Any], n_trades: int, rep: FidelityReport) -> None:
    """A valid stop never makes risk per share non-positive; many such refusals mean the
    sizer has a sign error (the 2026-12-19 short-side bug refused 17,535 of them)."""
    bad = sum(1 for r in rejections if str(r.reason).endswith("rshare_nonpositive"))
    total = bad + n_trades
    if total and bad / total > MAX_RSHARE_NONPOSITIVE_SHARE:
        rep.add("sizing_sign_canary", f"{bad} of {total} sized candidates had rshare <= 0")


def check_run(config: Any, day_results: list[Any]) -> FidelityReport:
    rep = FidelityReport()
    by_day: dict[str, list[Any]] = defaultdict(list)
    rejections: list[Any] = []
    for dr in day_results:
        rejections.extend(dr.rejections)
        for tr in dr.trades:
            rep.trades_checked += 1
            try:
                _check_trade(tr, rep)
            except (InvalidOperation, ValueError, TypeError) as exc:
                # a record the checks cannot parse is itself a defect, never a crash
                rep.add("malformed_trade", f"{getattr(tr, 'date', '?')} "
                        f"{getattr(tr, 'symbol', '?')}: {type(exc).__name__}")
                continue
            by_day[tr.date].append(tr)
    for trades in by_day.values():
        try:
            _check_portfolio_risk(config, trades, rep)
        except (InvalidOperation, ValueError, TypeError) as exc:
            rep.add("malformed_trade", f"{trades[0].date}: {type(exc).__name__}")
    _check_sizing_canary(rejections, rep.trades_checked, rep)
    return rep


def write_report(report: FidelityReport, output_dir: Path) -> Path:
    path = output_dir / "fidelity.json"
    path.write_text(report.to_json() + "\n")
    return path
