"""Backtest-vs-live drift monitor (backtest/drift.py): diff + aggregation math, skips,
quiet hours, atomic report write, import safety. No network, no real DB."""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from backtest import drift as dr

ET = ZoneInfo("America/New_York")
REPO = Path(__file__).resolve().parents[2]
D = date(2026, 12, 17)
NIGHT = datetime(2026, 12, 17, 21, 0, tzinfo=ET)  # after the live hours


def _t(hhmm: str) -> datetime:
    h, m = (int(x) for x in hhmm.split(":"))
    return datetime(2026, 12, 17, h, m, tzinfo=ET).astimezone(UTC)


def _session(**kw: Any) -> dict[str, Any]:
    row = {"id": "sid-1", "session": D, "scope": "paper:test", "strategy_version": "v",
           "feed": "iex", "frozen_at": _t("09:35"),
           "session_stats": json.dumps({"spy_below_sma200": True, "vix_stress": False})}
    row.update(kw)
    return row


def _cand(sym: str, rank: int, **kw: Any) -> dict[str, Any]:
    row = {"symbol": sym, "rvol_rank": rank, "rvol": "2.0", "or_open": "9.60",
           "or_high": "10.00", "or_low": "9.50", "or_close": "9.90", "or_volume": 50_000,
           "liquidity_volume": 1_000_000, "is_bullish": True, "atr14": "1.00",
           "entry_limit": "10.03", "stop_reference": "9.50"}
    row.update(kw)
    return row


def _pos(sym: str, qty: int, pnl: str | None, sells: list[str], entry: str = "10.03",
         filled: str = "09:40", closed: str = "15:45", state: str = "CLOSED") -> dict[str, Any]:
    return {"id": f"p-{sym}", "symbol": sym, "state": state, "signal_id": f"s-{sym}",
            "actual_quantity": qty, "actual_avg_entry": entry if qty else "0",
            "actual_stop_price": "9.50", "realized_pnl_usd": pnl,
            "submitted_at": _t(filled), "filled_at": _t(filled), "closed_at": _t(closed),
            "sell_types": sells}


def _sig(sym: str, decision: str, at: str = "09:39") -> dict[str, Any]:
    return {"id": f"s-{sym}-{at}", "symbol": sym, "signal_type": "BREAKOUT_LONG",
            "decision": decision, "rejection_reason": None, "trigger_time": _t(at),
            "trigger_price": "10.01", "quantity": None}


def _live(cands: list[dict], signals: list[dict], positions: list[dict],
          universe: list[dict] | None = None) -> dr.LiveSession:
    if universe is None:
        universe = [{"symbol": c["symbol"], "prior_close": "9.00", "source": "scan"}
                    for c in cands] + [{"symbol": "SPY", "prior_close": "600", "source":
                                        "etf_floor"}]
    return dr.parse_live_session(_session(), cands, universe, signals, positions)


def _trade(sym: str, *, entry: str = "10.03", qty: int = 100, reason: str = "EOD",
           gross: str = "50", net: str = "49", at: str = "09:41") -> SimpleNamespace:
    return SimpleNamespace(symbol=sym, qty=qty, signal_time=_t("09:39").isoformat(),
                           entry_time=_t(at).isoformat(), entry_price=entry,
                           exit_time=_t("15:45").isoformat(), exit_reason=reason,
                           gross_pnl=gross, net_pnl=net)


# ---------------------------------------------------------------------------
# live parsing
# ---------------------------------------------------------------------------


def test_parse_live_session_exit_reasons_and_inputs() -> None:
    live = _live(
        [_cand("AAA", 1), _cand("SPY", 2)],
        [_sig("AAA", "ELIGIBLE")],
        [_pos("AAA", 100, "-50.00", ["STOP"], closed="14:11"),
         _pos("SPY", 6, "60.99", ["STOP", "EXIT"]),
         _pos("CCCC", 0, "0", ["STOP"])],
        universe=[{"symbol": "AAA", "prior_close": "9.00", "source": "scan"},
                  {"symbol": "SPY", "prior_close": "696.15", "source": "etf_floor"}])
    reasons = {p.symbol: p.exit_reason for p in live.positions}
    assert reasons == {"AAA": "stopped", "SPY": "eod", "CCCC": "no_fill"}  # classify_exit
    assert live.spy_prior_close == Decimal("696.15")
    assert live.spy_below_sma200 is True and live.vix_stress is False
    assert [c.is_etf_floor for c in live.candidates] == [False, True]
    assert live.candidates[0].prior_close == Decimal("9.00")
    view = live.summary()
    assert view["positions"][0]["realized_pnl"] == "-50.00"
    json.dumps(view)  # serialisable


def test_pick_latest_completed() -> None:
    dates = [date(2026, 12, 16), date(2026, 12, 17)]
    assert dr.pick_latest_completed(dates, NIGHT) == date(2026, 12, 17)
    assert dr.pick_latest_completed(dates, datetime(2026, 12, 17, 15, 0, tzinfo=ET)) == \
        date(2026, 12, 16)
    assert dr.pick_latest_completed([], NIGHT) is None


# ---------------------------------------------------------------------------
# diff + aggregation math
# ---------------------------------------------------------------------------


def test_aggregate_both_live_only_sim_only_and_exit_mismatch() -> None:
    cands = [_cand(s, i + 1) for i, s in enumerate(["BOTH", "EXITX", "LONLY", "SONLY", "REJ"])]
    live = _live(
        cands,
        [_sig("BOTH", "ELIGIBLE"), _sig("EXITX", "ELIGIBLE"), _sig("LONLY", "ELIGIBLE"),
         _sig("REJ", "CANDLE_CLOSE_REJECTED")],
        [_pos("BOTH", 100, "40.00", ["STOP", "EXIT"], entry="10.00"),
         _pos("EXITX", 100, "-50.00", ["STOP"], closed="11:00"),
         _pos("LONLY", 100, "10.00", ["STOP", "EXIT"])])
    sim = dr.sim_from_engine_output(
        [_trade("BOTH", entry="10.01", gross="45", at="09:42"),
         _trade("EXITX", reason="EOD", gross="20"),
         _trade("SONLY", reason="STOP", gross="-30")],
        [("REJ", "t", "CANDLE_CLOSE_REJECTED"), ("LONLY", "t", "RELATIVE_WEAKNESS")])
    cmp_ = dr.build_comparison(live, {"conservative": sim, "optimistic": sim})
    m = cmp_["modes"]["conservative"]
    # U = {BOTH, EXITX, LONLY, SONLY, REJ}; mismatches LONLY (live only), SONLY (sim only)
    assert m["decision_universe"] == ["BOTH", "EXITX", "LONLY", "REJ", "SONLY"]
    assert m["decision_parity"] == 0.6
    assert m["entered_live_only"] == ["LONLY"] and m["entered_sim_only"] == ["SONLY"]
    # filled: live {BOTH, EXITX, LONLY}, sim {BOTH, EXITX, SONLY} -> 2 / 4
    assert m["entry_match_rate"] == 0.5
    # EXITX: live stopped vs sim eod -> 1 / 2
    assert m["exit_reason_match_rate"] == 0.5
    assert m["pnl_live"] == "0.00" and m["pnl_sim"] == "35.00" and m["pnl_gap"] == "35.00"
    assert m["healthy"] is False
    rows = {r["symbol"]: r for r in cmp_["symbols"]}
    both = rows["BOTH"]["sim"]["conservative"]
    assert both["entry"] == "both" and both["entry_time_delta_min"] == 2.0
    assert both["entry_price_delta_bps"] == 10.0 and both["pnl_delta"] == "5.00"
    assert rows["EXITX"]["sim"]["conservative"]["exit_reason_match"] is False
    assert rows["LONLY"]["sim"]["conservative"]["entry"] == "live_only"
    assert rows["SONLY"]["sim"]["conservative"]["entry"] == "sim_only"
    assert rows["REJ"]["sim"]["conservative"]["decision_match"] is True
    top = cmp_["metrics"]
    assert top["decision_parity"] == 0.6 and top["pnl_sim_optimistic"] == "35.00"
    assert top["pnl_sim_conservative"] == "35.00" and top["pnl_gap"] == "35.00"


def test_unfilled_order_counts_as_entered_on_both_sides() -> None:
    live = _live([_cand("CCCC", 1)], [_sig("CCCC", "ELIGIBLE")],
                 [_pos("CCCC", 0, "0", ["STOP"])])
    sim = dr.sim_from_engine_output([], [("CCCC", "t", "TTL_EXPIRED")])
    m = dr.aggregate(dr.live_by_symbol(live), sim)
    assert m["decision_parity"] == 1.0
    assert m["entry_match_rate"] is None and m["exit_reason_match_rate"] is None


def test_sim_exit_reason_mapping() -> None:
    sim = dr.sim_from_engine_output(
        [_trade("A", reason="BREAKEVEN"), _trade("B", reason="DAILY_LOSS_FLATTEN"),
         _trade("C", reason="EOD_DATA_GAP"), _trade("D", reason="TARGET")], [])
    assert {k: v.exit_reason for k, v in sim.items()} == {
        "A": "stopped", "B": "eod", "C": "eod", "D": "target_hit"}


def test_zero_trade_day() -> None:
    live = _live([_cand("AAA", 1)], [], [])
    cmp_ = dr.build_comparison(live, {"conservative": {}, "optimistic": {}})
    m = cmp_["metrics"]
    assert m["decision_parity"] is None and m["healthy"] is None
    assert m["entry_match_rate"] is None and m["exit_reason_match_rate"] is None
    assert m["pnl_live"] == "0.00" and m["pnl_sim_conservative"] == "0.00"


def test_all_rejected_day() -> None:
    live = _live([_cand("A", 1), _cand("B", 2)],
                 [_sig("A", "BEARISH_OR_DOJI"), _sig("B", "CANDLE_CLOSE_REJECTED")], [])
    sim = dr.sim_from_engine_output([], [("A", "t", "BEARISH_OR_DOJI")])
    m = dr.aggregate(dr.live_by_symbol(live), sim)
    assert m["decision_universe"] == ["A", "B"] and m["decision_parity"] == 1.0
    assert m["healthy"] is True and m["entry_match_rate"] is None


def test_resolve_equity() -> None:
    assert dr.resolve_equity(Decimal("5000"), None, Decimal(0))[:2] == (Decimal("5000"),
                                                                         "explicit")
    eq = dr.resolve_equity(None, lambda: (Decimal("100000.00"), "now"), Decimal("50.00"))
    assert eq[:2] == (Decimal("99950.00"), "derived")

    def boom() -> tuple[Decimal, str]:
        raise RuntimeError("api down")
    assert dr.resolve_equity(None, boom, Decimal(0))[:2] == (dr.DEFAULT_EQUITY, "default")
    assert dr.resolve_equity(None, None, Decimal(0))[1] == "default"


# ---------------------------------------------------------------------------
# replay through the engine (synthetic bars, offline)
# ---------------------------------------------------------------------------


def _bars_for(sym: str, path: dict[str, tuple[str, str, str, str]], flat: str) -> list[dict]:
    out = []
    t = _t("09:30")
    end = _t("16:00")
    while t < end:
        hhmm = t.astimezone(ET).strftime("%H:%M")
        o, h, lo, c = (Decimal(x) for x in path.get(hhmm, (flat, flat, flat, flat)))
        out.append({"ts": t.isoformat(), "open": o, "high": h, "low": lo, "close": c,
                    "volume": 1000, "symbol": sym})
        t += timedelta(minutes=1)
    return out


def test_replay_engine_on_frozen_candidates() -> None:
    live = _live([_cand("AAA", 1), _cand("BBB", 2)], [_sig("AAA", "ELIGIBLE")],
                 [_pos("AAA", 100, "2.00", ["STOP", "EXIT"])])
    # AAA: armed at 09:35 (close 9.95), crosses 09:36, confirms 09:37 (close 10.02 > OR
    # high), order at 09:38, fills on the 09:38 low; flat 10.05 to the EOD exit.
    aaa = _bars_for("AAA", {"09:35": ("9.90", "9.98", "9.90", "9.95"),
                            "09:36": ("9.96", "10.10", "9.95", "10.05"),
                            "09:37": ("10.04", "10.06", "10.01", "10.02"),
                            "09:38": ("10.02", "10.04", "9.99", "10.01")}, "10.05")
    bbb = _bars_for("BBB", {}, "9.80")  # never crosses
    sim, diag = dr.replay(live, aaa + bbb, "conservative", Decimal("100000"))
    assert sim["AAA"].filled and sim["AAA"].exit_reason == "eod"
    assert sim["AAA"].entry_time == _t("09:38")
    assert "BBB" not in sim or not sim["BBB"].entered
    assert diag["fills"] == 1 and diag["missing_bar_candidates"] == 0


# ---------------------------------------------------------------------------
# skips, quiet hours, report write
# ---------------------------------------------------------------------------


def _loader(live: dr.LiveSession | None) -> Any:
    calls: list[Any] = []

    def load(d: date | None, scope: str | None, now: datetime) -> tuple[Any, Decimal]:
        calls.append((d, scope, now))
        return live, Decimal(0)
    load.calls = calls  # type: ignore[attr-defined]
    return load


def test_no_market_data_skip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALPACA_KEY_ID", raising=False)
    monkeypatch.delenv("ALPACA_SECRET_KEY", raising=False)
    monkeypatch.delenv("BACKTEST_DATA_DIR", raising=False)
    monkeypatch.setenv("FORWARD_DATA_DIR", str(tmp_path / "forward"))
    monkeypatch.setenv(dr.DATA_ENV, str(tmp_path / "drift_data"))
    with pytest.raises(dr.DriftSkip) as exc:
        dr.ensure_minute_bars(D, ["AAA", "SPY"], root=tmp_path / "drift_data")
    assert exc.value.status == "no_market_data"

    live = _live([_cand("AAA", 1)], [_sig("AAA", "ELIGIBLE")],
                 [_pos("AAA", 100, "2.00", ["STOP", "EXIT"])])

    def no_replay(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("must not replay without bars")
    out = tmp_path / "out" / "r.json"
    rc = dr.run(d=D, out=out, equity=Decimal("1000"), now=NIGHT,
                is_trading_day=lambda _d: True, load_fn=_loader(live), replay_fn=no_replay)
    assert rc == 0
    rep = json.loads(out.read_text())
    assert rep["status"] == "no_market_data"
    assert rep["live"]["positions"][0]["symbol"] == "AAA"
    assert rep["metrics"]["pnl_live"] == "2.00"
    assert not (tmp_path / "drift_data" / "minute").exists()


def test_drift_root_must_not_overlap_research_or_forward(tmp_path: Path,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    from backtest.forward_data import ForwardDataError
    monkeypatch.setenv("BACKTEST_DATA_DIR", str(tmp_path / "backtest_data"))
    monkeypatch.setenv("FORWARD_DATA_DIR", str(tmp_path / "fwd"))
    with pytest.raises(ForwardDataError):
        dr.check_data_root(tmp_path / "backtest_data" / "drift")
    with pytest.raises(ForwardDataError):
        dr.check_data_root(tmp_path / "fwd" / "drift")
    dr.check_data_root(tmp_path / "drift_data")


def test_cached_bars_need_no_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("pyarrow")  # parquet cache; CI unit job has no backtest extra
    monkeypatch.delenv("BACKTEST_DATA_DIR", raising=False)
    monkeypatch.setenv("FORWARD_DATA_DIR", str(tmp_path / "fwd"))
    calls: list[list[str]] = []

    class FakeClient:
        def get_bars(self, symbols: list[str], **kw: Any) -> dict[str, list[dict]]:
            calls.append(list(symbols))
            assert kw["feed"] == "sip" and kw["adjustment"] == "raw"
            return {s: [{"t": "2026-12-17T14:35:00Z", "o": 1, "h": 2, "l": 1, "c": 2,
                         "v": 10}] for s in symbols if s != "NOBARS"}
    root = tmp_path / "drift_data"
    bars, digest = dr.ensure_minute_bars(D, ["AAA", "NOBARS", "SPY"], root=root,
                                         client_factory=FakeClient)
    assert calls == [["AAA", "NOBARS", "SPY"]] and digest
    assert {b["symbol"] for b in bars} == {"AAA", "SPY"}
    assert bars[0]["ts"] == "2026-12-17T14:35:00+00:00"
    # second run: everything already requested (incl. the symbol without bars) -> no fetch
    bars2, digest2 = dr.ensure_minute_bars(D, ["AAA", "NOBARS", "SPY"], root=root,
                                           client_factory=lambda: None)
    assert digest2 == digest and len(bars2) == 2 and len(calls) == 1


def test_quiet_hours_refusal(tmp_path: Path) -> None:
    load = _loader(None)
    rc = dr.run(d=D, out=tmp_path / "r.json", now=datetime(2026, 12, 17, 10, 0, tzinfo=ET),
                is_trading_day=lambda _d: True, load_fn=load)
    assert rc == 2 and load.calls == [] and not (tmp_path / "r.json").exists()
    # 16:15 ET is outside the live hours
    rc = dr.run(d=D, out=tmp_path / "r.json",
                now=datetime(2026, 12, 17, 16, 15, tzinfo=ET),
                is_trading_day=lambda _d: True, load_fn=load)
    assert rc == 0 and len(load.calls) == 1  # no session -> documented skip


def test_cli_drift_quiet_hours(monkeypatch: pytest.MonkeyPatch) -> None:
    from backtest import cli
    seen: dict[str, Any] = {}

    def fake_run(**kw: Any) -> int:
        seen.update(kw)
        return 2
    monkeypatch.setattr(dr, "run", fake_run)
    assert cli.main(["drift", "--date", "2026-12-17", "--max-minutes", "5"]) == 2
    assert seen["d"] == D and seen["max_minutes"] == 5.0 and seen["equity"] is None


def test_no_database_is_a_skip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv(dr.DB_ENV, raising=False)
    assert dr.run(d=None, out=tmp_path / "x.json", now=NIGHT,
                  is_trading_day=lambda _d: True) == 0
    assert not (tmp_path / "x.json").exists()


def test_full_report_written_atomically(tmp_path: Path) -> None:
    live = _live([_cand("AAA", 1)], [_sig("AAA", "ELIGIBLE")],
                 [_pos("AAA", 100, "2.00", ["STOP", "EXIT"])])
    sim = dr.sim_from_engine_output([_trade("AAA", gross="3")], [])

    def fake_replay(_live: Any, _bars: Any, mode: str, eq: Decimal) -> Any:
        assert eq == Decimal("1000")
        return sim, {"fills": 1, "mode": mode}
    out = tmp_path / "drift" / "2026-12-17.json"
    rc = dr.run(d=D, out=out, equity=Decimal("1000"), now=NIGHT,
                is_trading_day=lambda _d: True, load_fn=_loader(live),
                bars_fn=lambda _d, _s: ([], "bars-digest"), replay_fn=fake_replay,
                engine_digest_fn=lambda dd: f"engine({dd})")
    assert rc == 0
    rep = json.loads(out.read_text())
    assert rep["status"] == "ok" and rep["schema"] == dr.SCHEMA
    assert rep["engine_digest"] == "engine(bars-digest)"
    assert rep["inputs"]["data_digest"] == "bars-digest" and rep["inputs"]["live_digest"]
    assert rep["metrics"]["decision_parity"] == 1.0 and rep["metrics"]["pnl_gap"] == "1.00"
    assert rep["modes"]["optimistic"]["entry_diagnostics"]["mode"] == "optimistic"
    assert sorted(p.name for p in out.parent.iterdir()) == ["2026-12-17.json"]


def test_write_report_atomic_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "drift" / "d.json"
    dr.write_report(path, {"v": 1})
    assert json.loads(path.read_text()) == {"v": 1}

    def broken_replace(*_a: Any) -> None:
        raise OSError("disk full")
    monkeypatch.setattr(os, "replace", broken_replace)
    with pytest.raises(OSError):
        dr.write_report(path, {"v": 2})
    assert json.loads(path.read_text()) == {"v": 1}  # old report intact
    assert sorted(p.name for p in path.parent.iterdir()) == ["d.json"]  # no temp left


def test_default_out_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BACKTEST_RUNS_DIR", str(tmp_path / "runs"))
    assert dr.default_out_dir() == tmp_path / "runs" / "drift"
    monkeypatch.delenv("BACKTEST_RUNS_DIR")
    monkeypatch.delenv("EXPERIMENT_STATE_DIR", raising=False)
    assert dr.default_out_dir() == Path.home() / ".altoguarda" / "experiment-runner" / "drift"


# ---------------------------------------------------------------------------
# import safety: drift never imports anything that can place orders
# ---------------------------------------------------------------------------

FORBIDDEN_PREFIXES = (
    "app.execution", "app.brokers", "app.orb_entry", "app.orb_persist_entry",
    "app.orb_stops", "app.orb_fills", "app.orb_monitor", "app.orb_eod", "app.orb_risk",
    "app.orb_worker", "app.orb_session", "app.orb_cleanup", "app.orb_restore",
    "app.database", "app.services", "app.routers",
)
ALLOWED_APP_IMPORTS = {
    ("app.orb_utilities", "classify_exit"),
    ("app.research.alt_orb", "entry_limit_price"),
    ("app.research.alt_orb", "stop_at_or_low"),
}


def test_drift_imports_only_pure_app_functions() -> None:
    tree = ast.parse((REPO / "backtest" / "drift.py").read_text())
    app_imports: set[tuple[str, str]] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                assert not a.name.startswith("app"), a.name
                assert a.name not in ("httpx", "requests", "alpaca", "alpaca_trade_api")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith(FORBIDDEN_PREFIXES), node.module
            if node.module.startswith("app"):
                app_imports |= {(node.module, a.name) for a in node.names}
    assert app_imports <= ALLOWED_APP_IMPORTS, app_imports - ALLOWED_APP_IMPORTS
    src = (REPO / "backtest" / "drift.py").read_text()
    for name in ("AlpacaExecutor", "submit_entry", "submit_order", "cancel_order",
                 "PAPER_BASE", "get_assets"):
        assert name not in src, name


def test_importing_drift_loads_no_order_path() -> None:
    code = ("import sys, backtest.drift\n"
            "bad = [m for m in sys.modules if m.startswith(('app.execution', 'app.brokers',"
            " 'app.orb_entry', 'app.database', 'httpx'))]\n"
            "print(','.join(bad))\n")
    out = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True,
                         text=True, check=True, env={**os.environ, "PYTHONPATH": str(REPO)})
    assert out.stdout.strip() == ""


def test_drift_is_outside_the_engine_digest_closure() -> None:
    from backtest.engine_digest import engine_source_files
    assert "backtest/drift.py" not in engine_source_files(REPO)


def test_nightly_runs_drift_bounded_before_experiments_and_never_blocks() -> None:
    script = (REPO / "ops" / "experiment-nightly.sh").read_text()
    line = next(ln for ln in script.splitlines() if "backtest.cli drift" in ln)
    assert "--max-minutes" in line and line.rstrip().endswith("|| worst $?")
    assert script.index("backtest.cli drift") < script.index("experiments --repost-only")
    # after the live-hours gate and the pinned checkout
    assert script.index("refusing to run during live hours") < script.index("backtest.cli drift")
    assert script.index('PY="$VENV/bin/python"') < script.index("backtest.cli drift")
    drift_dir = script.split("DRIFT_DATA_DIR:=")[1].split("\n")[0]
    assert "backtest_data" not in drift_dir and "forward_data" not in drift_dir


# ── skip-lever counterfactuals ───────────────────────────────────────────────

def _row(sym, decisions, entered=False, filled=True, pnl="-42.50", opt="-40.00", qty=10):
    return {"symbol": sym, "live": {"decisions": decisions, "entered": entered},
            "sim": {"conservative": {"sim_filled": filled, "sim_quantity": qty, "sim_pnl_gross": pnl},
                    "optimistic": {"sim_pnl_gross": opt}}}


def test_skip_replay_items_only_vetoed_never_entered():
    from backtest.drift import skip_replay_items
    report = {"symbols": [
        _row("AAAA", ["CATALYST_VETO:OFFERING_REGISTERED"]),
        _row("BBBB", ["ELIGIBILITY_EXCLUDED:HALTED"], filled=False, pnl=None, opt=None, qty=0),
        _row("CCCC", ["ELIGIBLE"], entered=True),
        _row("DDDD", ["CATALYST_VETO:DELISTING"], entered=True),     # entered later: not a skip
        _row("EEEE", ["MAX_OPEN_POSITIONS"]),
    ]}
    items = skip_replay_items(report)
    assert [(i["symbol"], i["lever_id"]) for i in items] == [("AAAA", "catalyst_veto"),
                                                            ("BBBB", "eligibility_exclusion")]
    assert items[0]["sim_pnl_gross"] == -42.5 and items[0]["sim_pnl_optimistic"] == -40.0
    assert items[1]["sim_filled"] is False and items[1]["sim_pnl_gross"] is None


def test_post_skip_replays_best_effort(monkeypatch):
    from backtest import drift
    from backtest import experiment_runner as er
    monkeypatch.delenv("ALT_AGI_EXPERIMENT_RUNNER_TOKEN", raising=False)
    assert drift.post_skip_replays({"date": "2030-01-02"}).startswith("skipped")
    monkeypatch.setenv("ALT_AGI_EXPERIMENT_RUNNER_TOKEN", "tok")
    monkeypatch.setenv("ALT_AGI_API_URL", "http://agi")
    sent = {}

    def fake_post(self, sd, items, **kw):
        sent.update(sd=sd, items=items, **kw)
    monkeypatch.setattr(er.AltAgiClient, "post_skip_replays", fake_post)
    report = {"date": "2030-01-02", "engine_ref": "a" * 40, "engine_digest": "e" * 64,
              "skip_replay": {"items": [{"symbol": "AAAA"}]}}
    assert drift.post_skip_replays(report) == "posted 1 item(s)"
    assert sent["sd"] == "2030-01-02" and sent["items"] == [{"symbol": "AAAA"}]

    def boom(self, *a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(er.AltAgiClient, "post_skip_replays", boom)
    assert drift.post_skip_replays(report) == "failed: RuntimeError"
