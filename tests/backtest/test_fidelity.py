"""Known-answer tests for backtest/fidelity.py: each check passes a clean run and flags the
fingerprint of the defect it guards against (alt-data F-0002)."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace as NS

from backtest import fidelity
from backtest.config import production


def _trade(**kw: object) -> NS:
    base = dict(date="2022-03-02", symbol="AAAA", side="long", entry_price="100.00",
                stop_initial="99.00", qty=100, net_pnl="50.00", r_multiple="0.5",
                entry_time="2022-03-02T14:40:00Z", exit_time="2022-03-02T15:00:00Z",
                or_high="100.00", or_low="99.00", equity_before="100000")
    base.update(kw)
    return NS(**base)


def _cfg(max_portfolio_risk: str | None = "0.02") -> object:
    p = production()
    risk = None if max_portfolio_risk is None else Decimal(max_portfolio_risk)
    return replace(p, compounding=False, initial_equity=Decimal("100000"),
                   params=replace(p.params, max_portfolio_risk=risk))


def _day(trades: list[NS], rejections: list[NS] | None = None) -> NS:
    return NS(trades=trades, rejections=rejections or [])


def test_clean_run_passes() -> None:
    rep = fidelity.check_run(_cfg(), [_day([_trade()])])
    assert rep.passed and rep.trades_checked == 1 and rep.violations == {}


def test_r_multiple_on_planned_risk_is_flagged() -> None:
    # $50 net on $100 actual risk is 0.5R; the old engine reported it on a tiny rshare
    rep = fidelity.check_run(_cfg(), [_day([_trade(r_multiple="14.0")])])
    assert rep.violations == {"r_multiple_is_actual_risk": 1}


def test_stop_on_the_profit_side_is_flagged() -> None:
    short_bad = _trade(side="short", stop_initial="99.00", net_pnl="0", r_multiple="0")
    long_bad = _trade(stop_initial="101.00", net_pnl="0", r_multiple="0")
    rep = fidelity.check_run(_cfg(), [_day([short_bad, long_bad])])
    assert rep.violations == {"stop_on_losing_side": 2}


def test_gap_through_the_stop_stopped_out_at_once_is_not_flagged() -> None:
    # 2020-03-16 NCLH (optimistic arm): filled 10.28 below its 10.40 stop, stopped out in
    # the entry bar at 10.27; live, the OTO stop triggers immediately too
    gap = dict(entry_price="10.28", stop_initial="10.40", qty=461, net_pnl="-5.026288532",
               r_multiple="-0.0909", exit_reason="STOP", exit_price="10.27",
               entry_time="2020-03-16T13:47:00Z", exit_time="2020-03-16T13:47:00Z",
               or_high="10.50", or_low="10.40")
    rep = fidelity.check_run(_cfg(), [_day([_trade(**gap)])])
    assert rep.passed, rep.violations
    short_gap = _trade(side="short", entry_price="98.50", stop_initial="99.00",
                       net_pnl="-10", r_multiple="-0.2", exit_reason="STOP",
                       exit_price="98.60", exit_time="2022-03-02T14:40:00Z")
    assert fidelity.check_run(_cfg(), [_day([short_gap])]).passed


def test_wrong_side_stop_that_survives_the_entry_bar_is_flagged() -> None:
    held = _trade(entry_price="10.28", stop_initial="10.40", net_pnl="0", r_multiple="0",
                  exit_reason="STOP", exit_price="10.27")          # exit in a later bar
    better = _trade(entry_price="10.28", stop_initial="10.40", net_pnl="0", r_multiple="0",
                    exit_reason="STOP", exit_price="10.40",       # stop paid above the fill
                    exit_time="2022-03-02T14:40:00Z")
    eod = _trade(entry_price="10.28", stop_initial="10.40", net_pnl="0", r_multiple="0",
                 exit_reason="EOD", exit_price="10.27", exit_time="2022-03-02T14:40:00Z")
    rep = fidelity.check_run(_cfg(), [_day([held, better, eod])])
    assert rep.violations == {"stop_on_losing_side": 3}


def test_exit_before_entry_and_pre_freeze_entry_are_flagged() -> None:
    rep = fidelity.check_run(_cfg(), [_day([
        _trade(exit_time="2022-03-02T14:30:00Z"),
        _trade(symbol="BBBB", entry_time="2022-03-02T14:33:00Z"),   # 09:33 ET
    ])])
    assert rep.violations["exit_not_before_entry"] == 1
    assert rep.violations["entry_after_opening_range"] == 1


def test_overlapping_positions_beyond_the_portfolio_cap_are_flagged() -> None:
    # three overlapping positions of $1,000 risk each against a 2% x $100k = $2,000 cap:
    # the rank-order look-ahead let exactly this happen
    trades = [_trade(symbol=s, qty=1000, net_pnl="0", r_multiple="0") for s in ("A", "B", "C")]
    rep = fidelity.check_run(_cfg(), [_day(trades)])
    assert rep.violations == {"portfolio_risk_cap": 1}


def test_sequential_positions_within_the_cap_pass() -> None:
    a = _trade(symbol="A", qty=1500, net_pnl="0", r_multiple="0",
               entry_time="2022-03-02T14:40:00Z", exit_time="2022-03-02T15:00:00Z")
    b = _trade(symbol="B", qty=1500, net_pnl="0", r_multiple="0",
               entry_time="2022-03-02T15:10:00Z", exit_time="2022-03-02T15:30:00Z")
    assert fidelity.check_run(_cfg(), [_day([a, b])]).passed


def test_gap_fill_above_plan_is_not_a_false_breach() -> None:
    # filled 2.00 above the OR high: actual risk $3,000 but planned (from the OR) $1,000
    t = _trade(entry_price="102.00", qty=1000, net_pnl="0", r_multiple="0")
    assert fidelity.check_run(_cfg(), [_day([t])]).passed


def test_no_portfolio_cap_configured_skips_the_check() -> None:
    trades = [_trade(symbol=s, qty=1000, net_pnl="0", r_multiple="0") for s in ("A", "B", "C")]
    assert fidelity.check_run(_cfg(None), [_day(trades)]).passed


def test_sizing_sign_canary() -> None:
    refused = [NS(reason="ZERO_QTY:rshare_nonpositive") for _ in range(5)]
    rep = fidelity.check_run(_cfg(), [_day([_trade()], refused)])
    assert rep.violations == {"sizing_sign_canary": 1}


def test_report_is_written(tmp_path) -> None:
    rep = fidelity.check_run(_cfg(), [_day([_trade(r_multiple="9")])])
    path = fidelity.write_report(rep, tmp_path)
    assert '"passed": false' in path.read_text()


def test_experiment_runner_refuses_a_failed_run(tmp_path, monkeypatch) -> None:
    """The runner's engine call raises on a failed fidelity report, so the experiment is
    posted as a failure, never as a result."""
    import pytest

    import backtest.engine as eng
    from backtest.experiment_runner import arms

    def fake_run(config, output_dir, candidate_fn=None):
        rep = fidelity.check_run(_cfg(), [_day([_trade(r_multiple="9")])])
        fidelity.write_report(rep, output_dir)
        return []

    monkeypatch.setattr(eng, "run_backtest", fake_run)
    with pytest.raises(arms.FidelityError, match="r_multiple_is_actual_risk"):
        arms._default_engine(_cfg(), tmp_path)


def test_experiment_runner_accepts_a_clean_run(tmp_path, monkeypatch) -> None:
    import backtest.engine as eng
    from backtest.experiment_runner import arms

    def fake_run(config, output_dir, candidate_fn=None):
        fidelity.write_report(fidelity.check_run(_cfg(), [_day([_trade()])]), output_dir)
        return ["day"]

    monkeypatch.setattr(eng, "run_backtest", fake_run)
    assert arms._default_engine(_cfg(), tmp_path) == ["day"]


def test_malformed_trade_is_a_violation_not_a_crash() -> None:
    rep = fidelity.check_run(_cfg(), [_day([_trade(entry_price="", net_pnl="")])])
    assert rep.violations == {"malformed_trade": 1}
