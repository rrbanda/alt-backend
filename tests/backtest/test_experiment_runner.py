"""Experiment runner: split metrics, claim parsing, runner flow against a fake alt-agi."""
from __future__ import annotations

import dataclasses
import json
import math
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from backtest import experiment_runner as er
from backtest.config import StrategyParams
from backtest.experiment_catalog import Corner, build_catalog

ET = er.ET
NIGHT = datetime(2026, 12, 16, 20, 5, tzinfo=ET)  # Wednesday evening
SHA = "0123456789abcdef0123456789abcdef01234567"
EDIGEST = "e" * 64


def _trade(r: float, pnl: float) -> SimpleNamespace:
    return SimpleNamespace(r_multiple=str(r), net_pnl=str(pnl), side="long",
                           commission="0", fees="0", slippage_cost="0")


def _day(d: str, eq0: float, rs: list[float], risk: float = 100.0) -> SimpleNamespace:
    trades = [_trade(r, r * risk) for r in rs]
    eq1 = eq0 + sum(r * risk for r in rs)
    return SimpleNamespace(date=d, equity_start=Decimal(str(eq0)),
                           equity_end=Decimal(str(eq1)), trades=trades)


# ---------------------------------------------------------------------------
# metrics
# ---------------------------------------------------------------------------


def test_segment_metrics_math() -> None:
    days = [_day("2022-01-03", 10000, [1.0, -1.0]), _day("2022-01-04", 10000, [2.0]),
            _day("2022-01-05", 10200, [-1.0, -1.0])]
    m = er.segment_metrics(days)
    rs = [1.0, -1.0, 2.0, -1.0, -1.0]
    mean = sum(rs) / 5
    assert m["n_trades"] == 5
    assert m["mean_r"] == pytest.approx(mean) == pytest.approx(m["expectancy_r"])
    assert m["std_r"] == pytest.approx(math.sqrt(sum((r - mean) ** 2 for r in rs) / 4))
    assert m["hit_ratio"] == pytest.approx(2 / 5)
    assert m["profit_factor"] == pytest.approx(300 / 300)
    assert m["total_return"] == pytest.approx(0.0)
    assert m["max_drawdown"] == pytest.approx((10000 - 10200) / 10200)
    assert all(math.isfinite(float(v)) for v in m.values())


def test_segment_split_uses_segment_start_equity() -> None:
    days = [_day("2022-01-03", 10000, [1.0]), _day("2022-01-04", 10100, [1.0]),
            _day("2022-01-05", 10200, [-1.0])]
    claim = SimpleNamespace(start=date(2022, 1, 3), end=date(2022, 1, 5),
                            in_sample_end=date(2022, 1, 4), oos_start=date(2022, 1, 5))
    arms = er.arm_metrics(days, claim)  # type: ignore[arg-type]
    assert arms["full"]["n_trades"] == 3
    assert arms["in_sample"]["n_trades"] == 2 and arms["out_of_sample"]["n_trades"] == 1
    assert arms["in_sample"]["total_return"] == pytest.approx(0.02)
    assert arms["out_of_sample"]["total_return"] == pytest.approx(-100 / 10200)
    assert arms["out_of_sample"]["profit_factor"] == 0.0


def test_segment_metrics_empty_and_all_wins_are_finite() -> None:
    assert er.segment_metrics([])["n_trades"] == 0
    m = er.segment_metrics([_day("2022-01-03", 10000, [1.0, 2.0])])
    assert m["profit_factor"] == er.PROFIT_FACTOR_CAP


# ---------------------------------------------------------------------------
# guards
# ---------------------------------------------------------------------------


def test_quiet_hours() -> None:
    td = lambda d: d.weekday() < 5  # noqa: E731
    assert er.in_quiet_hours(datetime(2026, 12, 16, 9, 0, tzinfo=ET), td)
    assert er.in_quiet_hours(datetime(2026, 12, 16, 7, 30, tzinfo=ET), td)
    assert not er.in_quiet_hours(datetime(2026, 12, 16, 16, 15, tzinfo=ET), td)
    assert not er.in_quiet_hours(datetime(2026, 12, 16, 7, 29, tzinfo=ET), td)
    assert not er.in_quiet_hours(datetime(2026, 12, 19, 12, 0, tzinfo=ET), td)  # Saturday


WEEKDAY = lambda d: d.weekday() < 5  # noqa: E731


def test_next_deadline() -> None:
    assert er.next_deadline(NIGHT) == datetime(2026, 12, 17, 7, 0, tzinfo=ET)
    early = datetime(2026, 12, 17, 5, 0, tzinfo=ET)
    assert er.next_deadline(early) == datetime(2026, 12, 17, 7, 0, tzinfo=ET)
    assert er.next_deadline(NIGHT, max_hours=2) == NIGHT + timedelta(hours=2)


def test_deadline_start_0715_is_capped_at_todays_0730() -> None:
    """Launchd fires a missed job on wake at 07:15: next 07:00 is tomorrow, but the run
    must stop before today's session (and then refuses: < 30 min left)."""
    start = datetime(2026, 12, 17, 7, 15, tzinfo=ET)  # Thursday, trading day
    dl = er.next_deadline(start, is_trading_day=WEEKDAY)
    assert dl == datetime(2026, 12, 17, 7, 30, tzinfo=ET)
    assert er.too_close_to_deadline(start, dl)


def test_deadline_start_0650_keeps_0700_and_refuses() -> None:
    start = datetime(2026, 12, 17, 6, 50, tzinfo=ET)
    dl = er.next_deadline(start, is_trading_day=WEEKDAY)
    assert dl == datetime(2026, 12, 17, 7, 0, tzinfo=ET)
    assert er.too_close_to_deadline(start, dl)


def test_deadline_weekend_and_holiday_starts() -> None:
    sat = datetime(2026, 12, 19, 9, 0, tzinfo=ET)  # Saturday: not live hours
    assert not er.in_quiet_hours(sat, WEEKDAY)
    dl = er.next_deadline(sat, is_trading_day=WEEKDAY)
    assert dl == datetime(2026, 12, 20, 7, 0, tzinfo=ET)  # Sunday 07:00 (no session)
    # holiday (Christmas, Friday) with the real NYSE calendar
    xmas = datetime(2026, 12, 25, 7, 15, tzinfo=ET)
    assert not er.in_quiet_hours(xmas)
    assert er.next_deadline(xmas) == datetime(2026, 12, 26, 7, 0, tzinfo=ET)
    assert er.next_quiet_start(xmas) == datetime(2026, 12, 28, 7, 30, tzinfo=ET)
    # a weekend-long --max-hours run is still capped at Monday 07:30
    fri = datetime(2026, 12, 18, 20, 0, tzinfo=ET)
    assert er.next_deadline(fri, "07:00", max_hours=100, is_trading_day=WEEKDAY) == \
        datetime(2026, 12, 19, 7, 0, tzinfo=ET)
    assert er.next_deadline(datetime(2026, 12, 19, 7, 5, tzinfo=ET), "07:00",
                            is_trading_day=WEEKDAY) == datetime(2026, 12, 20, 7, 0,
                                                                tzinfo=ET)


@pytest.mark.parametrize("hhmm", ["07:30", "09:30", "16:14", "nonsense"])
def test_deadline_inside_live_hours_rejected(hhmm: str) -> None:
    with pytest.raises(ValueError):
        er.next_deadline(NIGHT, hhmm)
    assert er.parse_deadline_hhmm("16:15") and er.parse_deadline_hhmm("07:29")


def test_run_once_refuses_with_less_than_30_minutes(tmp_path: Path) -> None:
    start = datetime(2026, 12, 17, 7, 15, tzinfo=ET)
    fake = FakeAltAgi(_claim_payload())
    rc = er.run_once(fake.client(), runs_dir=tmp_path,
                     deadline=er.next_deadline(start, is_trading_day=WEEKDAY),
                     deps=_deps(FakeEngine(), now=start))
    assert rc == 2 and fake.calls == []


def test_arm_aborts_when_live_hours_reached_mid_run(tmp_path: Path) -> None:
    """Even with a (bad) deadline beyond 07:30, the per-day check aborts at 07:30."""
    clock = [datetime(2026, 12, 17, 7, 0, tzinfo=ET)]
    eng = FakeEngine(clock=clock, tick=timedelta(minutes=10))
    fake = FakeAltAgi(_claim_payload())
    rc = er.run_once(fake.client(), runs_dir=tmp_path,
                     deadline=datetime(2026, 12, 17, 12, 0, tzinfo=ET),
                     deps=_deps(eng, now=clock))
    assert rc == 1
    assert "live hours" in fake.posted("runner-failure")[0]["error"]


def test_split_dates_70_30() -> None:
    ise, oss = er.split_dates(date(2022, 1, 3), date(2022, 1, 14))  # 10 trading days
    assert (ise, oss) == (date(2022, 1, 11), date(2022, 1, 12))


@pytest.mark.parametrize(("start", "end", "ise", "oss"), [
    # 5 trading days: 3.5 → int() 3 (round() would give 4)
    (date(2022, 1, 3), date(2022, 1, 7), date(2022, 1, 5), date(2022, 1, 6)),
    # 8 trading days: 5.6 → int() 5 (round() would give 6)
    (date(2022, 1, 3), date(2022, 1, 12), date(2022, 1, 7), date(2022, 1, 10)),
])
def test_split_dates_floors_like_alt_agi(start: date, end: date, ise: date,
                                         oss: date) -> None:
    assert er.split_dates(start, end) == (ise, oss)


def test_parse_claim_v11_and_fallbacks() -> None:
    c = er.parse_claim(_claim_payload())
    assert (c.experiment_id, c.claim_id, c.phase) == ("exp-1", "clm-1", "replication")
    assert (c.start, c.in_sample_end, c.oos_start, c.end) == (
        date(2022, 1, 3), date(2022, 1, 5), date(2022, 1, 6), date(2022, 1, 7))
    with pytest.raises(er.ClaimError):
        er.parse_claim({"claim_id": "x", "experiment": {"experiment_id": "e"}})
    p = _claim_payload()
    p["window"] = {"start": "2022-01-07", "end": "2022-01-03"}
    with pytest.raises(er.ClaimError, match="before start"):
        er.parse_claim(p)


# ---------------------------------------------------------------------------
# runner flow against a fake alt-agi
# ---------------------------------------------------------------------------


def _claim_payload(overrides: dict[str, Any] | None = None, **kw: Any) -> dict[str, Any]:
    cat = build_catalog()
    p: dict[str, Any] = {
        "experiment": {"experiment_id": "exp-1", "hypothesis": "h"},
        "claim_id": "clm-1", "phase": "replication",
        "pinned": {"engine_ref": SHA, "engine_digest": EDIGEST, "baseline_digest": None},
        "window": {"start": "2022-01-03", "end": "2022-01-07",
                   "in_sample_end": "2022-01-05", "out_of_sample_start": "2022-01-06"},
        "catalog_version": cat["catalog_version"],
        "variant": {"base_preset": "production", "catalog_version": cat["catalog_version"],
                    "overrides": overrides if overrides is not None else {"rvol_min": 2.0}},
    }
    p.update(kw)
    return p


@dataclass
class FakeAltAgi:
    claim: dict[str, Any] | None
    calls: list[tuple[str, str, Any]] = field(default_factory=list)
    raw_paths: list[str] = field(default_factory=list)

    def handler(self, req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else None
        assert req.headers["authorization"] == "Bearer s3cret"
        self.calls.append((req.method, req.url.path, body))
        self.raw_paths.append(req.url.raw_path.decode())
        if req.url.path == "/v1/experiments/claim":
            return httpx.Response(204) if self.claim is None else httpx.Response(
                200, json=self.claim)
        return httpx.Response(200, json={"ok": True})

    def client(self) -> er.AltAgiClient:
        return er.AltAgiClient("http://agi", "s3cret",
                               transport=httpx.MockTransport(self.handler))

    def posted(self, suffix: str) -> list[Any]:
        return [b for m, p, b in self.calls if p.endswith(suffix)]


class FakeEngine:
    """Calls candidate_fn per weekday like run_backtest; trades depend on rvol_min."""

    def __init__(self, clock: list[datetime] | None = None, tick: timedelta | None = None):
        self.runs: list[Any] = []
        self.clock = clock
        self.tick = tick

    def __call__(self, config: Any, output_dir: Path, candidate_fn: Any = None) -> list[Any]:
        self.runs.append(config)
        output_dir.mkdir(parents=True, exist_ok=True)
        days, eq = [], 100000.0
        d = config.start
        while d <= config.end:
            if d.weekday() < 5:
                if self.clock is not None and self.tick is not None:
                    self.clock[0] += self.tick
                cands = candidate_fn(d, config.params)
                r = 0.5 if config.params.rvol_min > Decimal("1") else -0.25
                if getattr(config.params, "ambiguity_mode", None) == "optimistic":
                    r -= 0.125
                day = _day(d.isoformat(), eq, [r] * len(cands))
                eq = float(day.equity_end)
                days.append(day)
            d += timedelta(days=1)
        return days


EQUITY = Decimal("87654.32")  # pinned live equity used by the fake runner deps


def _v15_corners(modes: tuple[str, ...]) -> tuple[Corner, ...]:
    return tuple(Corner(m, (("ambiguity_mode", m),)) for m in modes)


def _deps(engine: Any, now: datetime | list[datetime] = NIGHT, ref: str = SHA,
          digest: str | None = "d1", ref_fn: Any = None,
          edigest: str = EDIGEST, modes: tuple[str, ...] = ()) -> er.RunnerDeps:
    clock = now if isinstance(now, list) else [now]
    pin_dir = Path(tempfile.mkdtemp(prefix="equity-pins-"))
    # most claims here are replications of exp-1: its primary pinned EQUITY
    (pin_dir / "exp-1.json").write_text(json.dumps({
        "experiment_id": "exp-1", "equity": str(EQUITY), "as_of": "2026-12-16T21:00:00+00:00",
        "source": "test", "pinned_at": "2026-12-16T21:05:00-05:00"}))
    deps = er.RunnerDeps(
        engine=engine,
        base_candidates=lambda d, p: [SimpleNamespace(symbol="AAA"), SimpleNamespace(symbol="BBB")],
        minute_symbols=lambda d: {"AAA"},
        now=lambda: clock[0], engine_ref=ref_fn or (lambda: ref), data_digest=lambda: digest,
        engine_digest=lambda data: edigest, is_trading_day=lambda d: d.weekday() < 5,
        corners=lambda ov: _v15_corners(modes),
        fetch_equity=lambda now, itd: (EQUITY, "2026-12-16T21:00:00+00:00"),
        equity_pin_dir=lambda: pin_dir,
    )

    def pinned(claim: er.Claim, runs_dir: Path, deadline: datetime) -> dict[str, Any]:
        # stands in for the pinned-worktree subprocess: same compute_arms, in-process
        er.claim_pin(claim)
        return er.compute_arms(claim, runs_dir=runs_dir, deadline=deadline, deps=deps,
                               catalog_version=build_catalog()["catalog_version"])
    deps.pinned_arms = pinned
    return deps


def test_runner_posts_result(tmp_path: Path) -> None:
    fake = FakeAltAgi(_claim_payload())
    eng = FakeEngine()
    rc = er.run_once(fake.client(), runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                     deps=_deps(eng))
    assert rc == 0
    assert [c[1] for c in fake.calls] == [
        "/v1/experiments/catalog", "/v1/experiments/claim",
        "/v1/experiments/exp-1/runner-result"]
    assert fake.calls[0][0] == "PUT" and fake.calls[0][2]["engine_ref"] == SHA
    body = fake.posted("runner-result")[0]
    assert body["claim_id"] == "clm-1" and body["phase"] == "replication"
    assert body["label"] == "BAR_MODELED" and body["engine_ref"] == SHA
    assert body["engine_digest"] == EDIGEST
    assert body["baseline_config_hash"] != body["variant_config_hash"]
    b, v = body["arms"]["baseline"], body["arms"]["variant"]
    assert b["full"]["n_trades"] == 10 and b["in_sample"]["n_trades"] == 6
    assert b["out_of_sample"]["n_trades"] == 4
    assert b["full"]["expectancy_r"] == pytest.approx(-0.25)
    assert v["full"]["expectancy_r"] == pytest.approx(0.5)
    assert any("no cached minute bars" in n for n in body["notes"])
    assert eng.runs[1].params.rvol_min == Decimal("2.0")
    assert eng.runs[0].params.rvol_min == Decimal("1.0")


def test_runner_204_is_idle(tmp_path: Path) -> None:
    fake = FakeAltAgi(None)
    rc = er.run_once(fake.client(), runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                     deps=_deps(FakeEngine()))
    assert rc == er.RC_IDLE
    assert [c[1] for c in fake.calls] == ["/v1/experiments/catalog", "/v1/experiments/claim"]


def test_runner_refuses_market_hours(tmp_path: Path) -> None:
    fake = FakeAltAgi(_claim_payload())
    noon = datetime(2026, 12, 16, 12, 0, tzinfo=ET)
    rc = er.run_once(fake.client(), runs_dir=tmp_path, deadline=er.next_deadline(noon),
                     deps=_deps(FakeEngine(), now=noon))
    assert rc == 2 and fake.calls == []


@pytest.mark.parametrize("overrides,fragment", [
    ({"rvol_min": 0.5}, "overrides rejected"),
    ({"no_such_param": 1}, "not in the catalog"),
])
def test_runner_posts_failure_on_invalid_overrides(tmp_path: Path, overrides: Any,
                                                   fragment: str) -> None:
    fake = FakeAltAgi(_claim_payload(overrides))
    eng = FakeEngine()
    rc = er.run_once(fake.client(), runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                     deps=_deps(eng))
    assert rc == 1 and eng.runs == []
    fail = fake.posted("runner-failure")
    assert fail and fail[0]["claim_id"] == "clm-1" and fragment in fail[0]["error"]
    assert "s3cret" not in fail[0]["error"]


def test_runner_posts_failure_on_catalog_mismatch(tmp_path: Path) -> None:
    fake = FakeAltAgi(_claim_payload(catalog_version="0" * 64))
    rc = er.run_once(fake.client(), runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                     deps=_deps(FakeEngine()))
    assert rc == 1 and "catalog_version mismatch" in fake.posted("runner-failure")[0]["error"]


def test_runner_posts_failure_on_engine_exception(tmp_path: Path) -> None:
    def boom(*a: Any, **k: Any) -> list[Any]:
        raise RuntimeError("engine exploded")
    fake = FakeAltAgi(_claim_payload())
    rc = er.run_once(fake.client(), runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                     deps=_deps(boom))
    assert rc == 1
    assert "RuntimeError: engine exploded" in fake.posted("runner-failure")[0]["error"]
    assert fake.posted("runner-result") == []


def test_runner_deadline_aborts_arm(tmp_path: Path) -> None:
    clock = [datetime(2026, 12, 17, 6, 20, tzinfo=ET)]
    eng = FakeEngine(clock=clock, tick=timedelta(minutes=10))
    fake = FakeAltAgi(_claim_payload())
    deadline = er.next_deadline(clock[0], is_trading_day=WEEKDAY)  # 07:00 same morning
    rc = er.run_once(fake.client(), runs_dir=tmp_path, deadline=deadline,
                     deps=_deps(eng, now=clock))
    assert rc == 1
    err = fake.posted("runner-failure")[0]["error"]
    assert err.startswith("DeadlineExceeded")
    assert fake.posted("runner-result") == []


def test_baseline_cache_hit_and_window_keyed(tmp_path: Path) -> None:
    eng = FakeEngine()
    deps = _deps(eng)
    dl = er.next_deadline(NIGHT)
    for _ in range(2):
        assert er.run_once(FakeAltAgi(_claim_payload()).client(), runs_dir=tmp_path,
                           deadline=dl, deps=deps) == 0
    # first: baseline + variant; second: variant only (baseline from cache)
    assert [r.name for r in eng.runs] == ["experiment-baseline", "experiment-variant",
                                          "experiment-variant"]
    fake = FakeAltAgi(_claim_payload())
    er.run_once(fake.client(), runs_dir=tmp_path, deadline=dl, deps=deps)
    body = fake.posted("runner-result")[0]
    assert any("baseline cache hit" in n for n in body["notes"])
    assert body["arms"]["baseline"]["full"]["n_trades"] == 10
    # a different window (e.g. replication) recomputes the baseline
    other = _claim_payload(window={"start": "2022-01-10", "end": "2022-01-14"})
    er.run_once(FakeAltAgi(other).client(), runs_dir=tmp_path, deadline=dl, deps=deps)
    assert [r.name for r in eng.runs][-2:] == ["experiment-baseline", "experiment-variant"]


def test_unclean_checkout_refuses_before_claim(tmp_path: Path) -> None:
    def unclean() -> str:
        raise er.UncleanCheckout("3 uncommitted/untracked paths")
    eng, fake = FakeEngine(), FakeAltAgi(_claim_payload())
    rc = er.run_once(fake.client(), runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                     deps=_deps(eng, ref_fn=unclean))
    assert rc == 2 and fake.calls == [] and eng.runs == []


@pytest.mark.parametrize("ref", ["abc123", SHA + "-dirty", "unknown", SHA.upper()])
def test_non_sha_engine_ref_never_posts_a_result(tmp_path: Path, ref: str) -> None:
    fake = FakeAltAgi(_claim_payload())
    rc = er.run_once(fake.client(), runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                     deps=_deps(FakeEngine(), ref=ref))
    assert rc == 1 and fake.posted("runner-result") == []
    assert "not a clean 40-hex" in fake.posted("runner-failure")[0]["error"]


def _git(repo: Path, *args: str) -> None:
    import subprocess  # noqa: PLC0415
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t",
                    *args], check=True, capture_output=True)


def test_pinned_engine_ref_requires_clean_origin_main(tmp_path: Path) -> None:
    origin, repo = tmp_path / "origin", tmp_path / "repo"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    (origin / "f.txt").write_text("1\n")
    _git(origin, "add", "f.txt")
    _git(origin, "commit", "-qm", "init")
    _git(tmp_path, "clone", "-q", str(origin), str(repo))
    ref = er.pinned_engine_ref(repo)
    assert len(ref) == 40 and all(c in "0123456789abcdef" for c in ref)
    (repo / "f.txt").write_text("2\n")  # tracked modification
    with pytest.raises(er.UncleanCheckout, match="uncommitted"):
        er.pinned_engine_ref(repo)
    _git(repo, "checkout", "-q", "f.txt")
    (repo / "new.txt").write_text("x")  # untracked file
    with pytest.raises(er.UncleanCheckout, match="uncommitted"):
        er.pinned_engine_ref(repo)
    (repo / "new.txt").unlink()
    _git(repo, "commit", "-q", "--allow-empty", "-m", "local")  # HEAD ahead of origin/main
    with pytest.raises(er.UncleanCheckout, match="origin/main"):
        er.pinned_engine_ref(repo)
    with pytest.raises(er.UncleanCheckout):
        er.pinned_engine_ref(tmp_path / "not-a-repo")
    assert len(er.describe_ref(repo)) == 40  # clean, ahead of main: informational only


def test_daily_arrays_cover_every_trading_day_identically(tmp_path: Path) -> None:
    class GappyEngine(FakeEngine):
        """Variant arm skips 2022-01-05 entirely (no candidates → no day result)."""

        def __call__(self, config: Any, output_dir: Path, candidate_fn: Any = None) -> list[Any]:
            days = super().__call__(config, output_dir, candidate_fn)
            if config.name == "experiment-variant":
                days = [d for d in days if d.date != "2022-01-05"]
            return days

    fake = FakeAltAgi(_claim_payload())
    assert er.run_once(fake.client(), runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                       deps=_deps(GappyEngine())) == 0
    body = fake.posted("runner-result")[0]
    want = {"full": ["2022-01-03", "2022-01-04", "2022-01-05", "2022-01-06", "2022-01-07"],
            "in_sample": ["2022-01-03", "2022-01-04", "2022-01-05"],
            "out_of_sample": ["2022-01-06", "2022-01-07"]}
    for seg, dates in want.items():
        for arm in ("baseline", "variant"):
            block = body["arms"][arm][seg]
            daily = block["daily"]
            assert [x["date"] for x in daily] == dates
            assert sum(x["n"] for x in daily) == block["n_trades"]
            assert sum(x["sum_r"] for x in daily) == pytest.approx(
                block["n_trades"] * block["mean_r"], rel=1e-9)
    var_full = body["arms"]["variant"]["full"]["daily"]
    assert var_full[2] == {"date": "2022-01-05", "sum_r": 0.0, "n": 0}
    assert body["arms"]["baseline"]["full"]["daily"][2]["n"] == 2


def test_daily_series_rejects_trades_on_non_trading_days() -> None:
    days = [_day("2022-01-08", 10000, [1.0])]  # Saturday
    with pytest.raises(ValueError, match="non-trading"):
        er.daily_series(days, date(2022, 1, 3), date(2022, 1, 9), lambda d: d.weekday() < 5)


def test_baseline_digest_is_window_independent(tmp_path: Path) -> None:
    from backtest.experiment_catalog import build_run_config  # noqa: PLC0415
    a = build_run_config(None, date(2022, 1, 3), date(2022, 1, 7), "b")
    b = build_run_config(None, date(2016, 1, 4), date(2019, 1, 3), "other")
    v = build_run_config({"rvol_min": 2.0}, date(2022, 1, 3), date(2022, 1, 7), "v")
    assert er.baseline_digest(a) == er.baseline_digest(b)
    assert er.baseline_digest(a) != er.baseline_digest(v)
    assert len(er.baseline_digest(a)) == 64
    fake = FakeAltAgi(_claim_payload())
    er.run_once(fake.client(), runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                deps=_deps(FakeEngine()))
    posted = fake.posted("runner-result")[0]
    pinned = build_run_config(None, date(2022, 1, 3), date(2022, 1, 7), "b",
                              account_equity=EQUITY)
    assert posted["baseline_digest"] == er.baseline_digest(pinned)
    # account scale: the sizing equity and compounding are part of the digest
    assert er.baseline_digest(pinned) != er.baseline_digest(a)
    assert any(f"account equity {EQUITY}" in n and "compounding off" in n
               for n in posted["notes"])


def test_client_rejects_missing_token() -> None:
    with pytest.raises(ValueError):
        er.AltAgiClient("http://agi", "")


def test_http_error_message_has_no_token() -> None:
    def h(req: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"detail": "forbidden"})
    c = er.AltAgiClient("http://agi", "s3cret", transport=httpx.MockTransport(h))
    with pytest.raises(RuntimeError) as ei:
        c.claim()
    assert "403" in str(ei.value) and "s3cret" not in str(ei.value)


@pytest.mark.parametrize("payload_patch,fragment", [
    ({"experiment": {"experiment_id": "../../etc"}}, "path-safe"),
    ({"phase": "../x"}, "unknown phase"),
])
def test_unsafe_id_or_phase_posts_failure_and_writes_nothing(
        tmp_path: Path, payload_patch: dict[str, Any], fragment: str) -> None:
    fake = FakeAltAgi(_claim_payload(**payload_patch))
    eng = FakeEngine()
    rc = er.run_once(fake.client(), runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                     deps=_deps(eng))
    assert rc == 1 and eng.runs == []
    fail = [(p, b) for m, p, b in fake.calls if p.endswith("runner-failure")]
    assert fail and fragment in fail[0][1]["error"]
    raw = [r for r in fake.raw_paths if r.endswith("runner-failure")][0]
    assert "/../" not in raw  # id is one URL-quoted path segment, never traversal
    assert list(tmp_path.iterdir()) == []


def test_claim_without_ids_is_logged_not_crashing(tmp_path: Path) -> None:
    fake = FakeAltAgi({"experiment": {}, "window": {}})
    rc = er.run_once(fake.client(), runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                     deps=_deps(FakeEngine()))
    assert rc == 1 and fake.posted("runner-failure") == []


class FlakyAltAgi(FakeAltAgi):
    """runner-result raises a transport error while `down` is True."""

    down: bool = True

    def handler(self, req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("runner-result") and self.down:
            raise httpx.ConnectError("alt-agi down")
        return super().handler(req)


def test_result_persisted_during_outage_is_reposted_before_next_claim(
        tmp_path: Path) -> None:
    payload = _claim_payload(claim_expires_at="2026-12-17T20:05:00+00:00")
    fake = FlakyAltAgi(payload)
    dl = er.next_deadline(NIGHT)
    assert er.run_once(fake.client(), runs_dir=tmp_path, deadline=dl,
                       deps=_deps(FakeEngine())) == 1
    pending = tmp_path / "exp-1" / "replication" / er.PENDING
    assert pending.exists() and fake.posted("runner-failure") == []
    # next night alt-agi is back: re-post first, then claim (nothing queued)
    fake.down, fake.claim = False, None
    fake.calls.clear()
    assert er.run_once(fake.client(), runs_dir=tmp_path, deadline=dl,
                       deps=_deps(FakeEngine())) == er.RC_IDLE
    assert [c[1] for c in fake.calls] == [
        "/v1/experiments/exp-1/runner-result", "/v1/experiments/catalog",
        "/v1/experiments/claim"]
    assert not pending.exists() and (pending.parent / er.POSTED).exists()


def test_pending_result_still_unreachable_blocks_claim(tmp_path: Path) -> None:
    fake = FlakyAltAgi(_claim_payload())
    dl = er.next_deadline(NIGHT)
    er.run_once(fake.client(), runs_dir=tmp_path, deadline=dl, deps=_deps(FakeEngine()))
    fake.calls.clear()
    assert er.run_once(fake.client(), runs_dir=tmp_path, deadline=dl,
                       deps=_deps(FakeEngine())) == 2
    assert fake.calls == []  # neither catalog nor claim while a result is pending
    assert (tmp_path / "exp-1" / "replication" / er.PENDING).exists()


def test_expired_pending_result_is_not_reposted(tmp_path: Path) -> None:
    fake = FlakyAltAgi(_claim_payload(claim_expires_at="2026-12-17T02:00:00+00:00"))
    dl = er.next_deadline(NIGHT)
    er.run_once(fake.client(), runs_dir=tmp_path, deadline=dl, deps=_deps(FakeEngine()))
    fake.down, fake.claim = False, None
    fake.calls.clear()
    later = NIGHT + timedelta(hours=2)  # 03:05 UTC, after the 02:00 UTC expiry
    er.run_once(fake.client(), runs_dir=tmp_path, deadline=er.next_deadline(later),
                deps=_deps(FakeEngine(), now=later))
    assert fake.posted("runner-result") == []
    assert (tmp_path / "exp-1" / "replication" / er.EXPIRED).exists()


def test_baseline_cache_keyed_by_engine_digest_not_engine_ref(tmp_path: Path) -> None:
    eng = FakeEngine()
    dl = er.next_deadline(NIGHT)
    assert er.run_once(FakeAltAgi(_claim_payload()).client(), runs_dir=tmp_path, deadline=dl,
                       deps=_deps(eng)) == 0
    # main moved (new engine_ref) but the engine code did not: cache hit
    fake = FakeAltAgi(_claim_payload())
    assert er.run_once(fake.client(), runs_dir=tmp_path, deadline=dl,
                       deps=_deps(eng, ref="f" * 40)) == 0
    assert any("baseline cache hit" in n for n in fake.posted("runner-result")[0]["notes"])
    assert [r.name for r in eng.runs].count("experiment-baseline") == 1
    # engine code changed: baseline recomputed
    fake = FakeAltAgi(_claim_payload())
    er.run_once(fake.client(), runs_dir=tmp_path, deadline=dl,
                deps=_deps(eng, edigest="a" * 64))
    assert [r.name for r in eng.runs].count("experiment-baseline") == 2
    assert fake.posted("runner-result")[0]["engine_digest"] == "a" * 64


def test_invalid_engine_digest_posts_failure(tmp_path: Path) -> None:
    fake = FakeAltAgi(_claim_payload())
    rc = er.run_once(fake.client(), runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                     deps=_deps(FakeEngine(), edigest="nope"))
    assert rc == 1 and fake.posted("runner-result") == []
    assert "engine_digest" in fake.posted("runner-failure")[0]["error"]


@dataclass
class StatusAltAgi(FakeAltAgi):
    """runner-result answers `status` while it is set."""

    status: int | None = 503

    def handler(self, req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("runner-result") and self.status is not None:
            self.calls.append((req.method, req.url.path, json.loads(req.content)))
            return httpx.Response(self.status, json={"detail": "x"})
        return super().handler(req)


@pytest.mark.parametrize("status", [500, 502, 503, 408, 429])
def test_transient_http_error_keeps_result_pending(tmp_path: Path, status: int) -> None:
    payload = _claim_payload(claim_expires_at="2026-12-17T20:05:00+00:00")
    fake = StatusAltAgi(payload, status=status)
    dl = er.next_deadline(NIGHT)
    assert er.run_once(fake.client(), runs_dir=tmp_path, deadline=dl,
                       deps=_deps(FakeEngine())) == 1
    pending = tmp_path / "exp-1" / "replication" / er.PENDING
    assert pending.exists() and not (pending.parent / er.REJECTED).exists()
    assert fake.posted("runner-failure") == []
    # still failing on the next night: no new claim
    fake.calls.clear()
    assert er.run_once(fake.client(), runs_dir=tmp_path, deadline=dl,
                       deps=_deps(FakeEngine())) == 2
    assert [c[1] for c in fake.calls] == ["/v1/experiments/exp-1/runner-result"]
    assert pending.exists()
    # recovered: re-posted, then claim
    fake.status, fake.claim = None, None
    fake.calls.clear()
    assert er.run_once(fake.client(), runs_dir=tmp_path, deadline=dl,
                       deps=_deps(FakeEngine())) == er.RC_IDLE
    assert not pending.exists() and (pending.parent / er.POSTED).exists()


@pytest.mark.parametrize("status", [400, 409, 422])
def test_definitive_4xx_rejects_result_and_posts_failure(tmp_path: Path, status: int) -> None:
    fake = StatusAltAgi(_claim_payload(), status=status)
    assert er.run_once(fake.client(), runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                       deps=_deps(FakeEngine())) == 1
    d = tmp_path / "exp-1" / "replication"
    assert (d / er.REJECTED).exists() and not (d / er.PENDING).exists()
    assert "result rejected" in fake.posted("runner-failure")[0]["error"]


def test_repost_definitive_4xx_rejects_and_continues(tmp_path: Path) -> None:
    payload = _claim_payload(claim_expires_at="2026-12-17T20:05:00+00:00")
    fake = FlakyAltAgi(payload)
    dl = er.next_deadline(NIGHT)
    er.run_once(fake.client(), runs_dir=tmp_path, deadline=dl, deps=_deps(FakeEngine()))
    status_fake = StatusAltAgi(None, status=422)
    assert er.run_once(status_fake.client(), runs_dir=tmp_path, deadline=dl,
                       deps=_deps(FakeEngine())) == er.RC_IDLE
    assert (tmp_path / "exp-1" / "replication" / er.REJECTED).exists()


# ---------------------------------------------------------------------------
# contract v1.5: ambiguity modes
# ---------------------------------------------------------------------------

MODES = ("conservative", "optimistic")
needs_mode_field = pytest.mark.skipif(
    "ambiguity_mode" not in {f.name for f in dataclasses.fields(StrategyParams)},
    reason="engine without StrategyParams.ambiguity_mode")


@needs_mode_field
def test_both_modes_posted_and_consistent(tmp_path: Path) -> None:
    fake, eng = FakeAltAgi(_claim_payload()), FakeEngine()
    rc = er.run_once(fake.client(), runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                     deps=_deps(eng, modes=MODES))
    assert rc == 0
    body = fake.posted("runner-result")[0]
    assert set(body["modes"]) == set(MODES)
    assert body["arms"] == body["modes"]["conservative"]
    cons, opt = body["modes"]["conservative"], body["modes"]["optimistic"]
    assert cons["baseline"]["full"]["expectancy_r"] == pytest.approx(-0.25)
    assert opt["baseline"]["full"]["expectancy_r"] == pytest.approx(-0.375)
    assert opt["variant"]["full"]["expectancy_r"] == pytest.approx(0.375)
    for seg in ("full", "in_sample", "out_of_sample"):  # same days, same metric keys
        for arm in ("baseline", "variant"):
            assert set(opt[arm][seg]) == set(cons[arm][seg])
            assert [d["date"] for d in opt[arm][seg]["daily"]] == \
                [d["date"] for d in cons[arm][seg]["daily"]]
    assert [(r.name, r.params.ambiguity_mode) for r in eng.runs] == [
        ("experiment-baseline", "conservative"), ("experiment-variant", "conservative"),
        ("experiment-baseline", "optimistic"), ("experiment-variant", "optimistic")]
    # hashes / digest are the conservative reading (== the preset default)
    cons_cfg = er.build_run_config(None, date(2022, 1, 3), date(2022, 1, 7),
                                   "experiment-baseline", "conservative",
                                   account_equity=EQUITY)
    assert body["baseline_config_hash"] == er.config_hash(cons_cfg)
    assert body["baseline_digest"] == er.baseline_digest(cons_cfg)
    assert any("conservative and optimistic" in n for n in body["notes"])
    # the persisted envelope carries modes too (re-post after an outage)
    env = json.loads((tmp_path / "exp-1" / "replication" / er.POSTED).read_text())
    assert env["body"]["modes"] == body["modes"]


def test_unsupported_engine_posts_arms_only(tmp_path: Path,
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    """Engine without ambiguity_mode (pre-#54): only ``arms``, flagged in the notes."""
    from backtest import experiment_catalog as ec
    monkeypatch.setattr(ec, "engine_features", lambda: ec.LEGACY_ENGINE)
    for mod in (er.arms, er.runner):          # the modules that call engine_features
        monkeypatch.setattr(mod, "engine_features", lambda: ec.LEGACY_ENGINE)
    fake, eng = FakeAltAgi(_claim_payload()), FakeEngine()
    deps = er.RunnerDeps(**{**_deps(eng).__dict__,
                            "corners": lambda ov: ec.corner_set(ov)})
    assert er.run_once(fake.client(), runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                       deps=deps) == 0
    body = fake.posted("runner-result")[0]
    assert "modes" not in body and len(eng.runs) == 2
    assert all(getattr(r.params, "ambiguity_mode", "conservative") == "conservative"
               for r in eng.runs)
    assert any("ambiguity robustness unavailable" in n for n in body["notes"])
    assert any("stop entries at the OR boundary" in n for n in body["notes"])


def test_default_modes_follow_engine_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    from backtest import experiment_catalog as ec
    for mod in (er.arms, er.runner):
        monkeypatch.setattr(mod, "engine_features", lambda: ec.LIVE_ENTRY_ENGINE)
    assert [c.name for c in er.RunnerDeps().corners({"rvol_min": 2.0})] == list(MODES)
    for mod in (er.arms, er.runner):          # the modules that call engine_features
        monkeypatch.setattr(mod, "engine_features", lambda: ec.LEGACY_ENGINE)
    assert er.RunnerDeps().corners({"rvol_min": 2.0}) == ()


def test_baseline_cache_key_per_mode() -> None:
    cfg = er.build_run_config(None, date(2022, 1, 3), date(2022, 1, 7), "b")
    keys = {m: er.baseline_cache_key(cfg, EDIGEST, m) for m in (None, *MODES)}
    assert len(set(keys.values())) == 3
    # no mode → the v1.4 key (existing caches of mode-less engines stay valid)
    import hashlib  # noqa: PLC0415
    v14 = hashlib.sha256(json.dumps(
        {"engine_digest": EDIGEST, "baseline_digest": er.baseline_digest(cfg),
         "start": "2022-01-03", "end": "2022-01-07"}, sort_keys=True).encode()).hexdigest()
    assert keys[None] == v14


@needs_mode_field
def test_baseline_cache_hit_per_mode(tmp_path: Path) -> None:
    eng = FakeEngine()
    deps, dl = _deps(eng, modes=MODES), er.next_deadline(NIGHT)
    first = FakeAltAgi(_claim_payload())
    assert er.run_once(first.client(), runs_dir=tmp_path, deadline=dl, deps=deps) == 0
    second = FakeAltAgi(_claim_payload())
    assert er.run_once(second.client(), runs_dir=tmp_path, deadline=dl, deps=deps) == 0
    assert [r.name for r in eng.runs[4:]] == ["experiment-variant", "experiment-variant"]
    assert len(list((tmp_path / "baselines").iterdir())) == 2  # one cache dir per mode
    body = second.posted("runner-result")[0]
    assert sum("baseline cache hit" in n for n in body["notes"]) == 2
    assert body["modes"] == first.posted("runner-result")[0]["modes"]


@needs_mode_field
def test_deadline_projection_aborts_early_with_doubled_work(tmp_path: Path) -> None:
    """4 arm runs x 5 days at 4 min/day = 80 min > the 60 min to 07:00: the projection
    aborts after the first PROJECTION_MIN_DAYS days instead of running into the deadline."""
    clock = [datetime(2026, 12, 17, 6, 0, tzinfo=ET)]
    eng = FakeEngine(clock=clock, tick=timedelta(minutes=4))
    fake = FakeAltAgi(_claim_payload())
    deadline = er.next_deadline(clock[0], is_trading_day=WEEKDAY)
    rc = er.run_once(fake.client(), runs_dir=tmp_path, deadline=deadline,
                     deps=_deps(eng, now=clock, modes=MODES))
    assert rc == 1 and fake.posted("runner-result") == []
    err = fake.posted("runner-failure")[0]["error"]
    assert err.startswith("DeadlineExceeded") and "projected finish" in err
    assert clock[0] <= datetime(2026, 12, 17, 6, 30, tzinfo=ET)  # aborted early
    assert len(eng.runs) == 2


def test_same_rate_without_modes_fits_the_deadline(tmp_path: Path) -> None:
    """Same per-day cost, one reading only (2 runs x 5 days = 40 min): finishes."""
    clock = [datetime(2026, 12, 17, 6, 0, tzinfo=ET)]
    eng = FakeEngine(clock=clock, tick=timedelta(minutes=4))
    fake = FakeAltAgi(_claim_payload())
    deadline = er.next_deadline(clock[0], is_trading_day=WEEKDAY)
    assert er.run_once(fake.client(), runs_dir=tmp_path, deadline=deadline,
                       deps=_deps(eng, now=clock)) == 0
    assert clock[0] == datetime(2026, 12, 17, 6, 40, tzinfo=ET)


def test_work_budget_projection_counts_cached_runs_out() -> None:
    days = [date(2022, 1, 3) + timedelta(days=i) for i in range(5)]
    clock = [datetime(2026, 12, 17, 5, 0, tzinfo=ET)]
    b = er.WorkBudget(deadline=datetime(2026, 12, 17, 7, 0, tzinfo=ET),
                      now=lambda: clock[0], days=days, runs=3)
    b.start_run()
    assert b.projected_finish(days[2]) is None  # too few days to trust a rate
    clock[0] += timedelta(minutes=50)
    b.finish_run()  # 5 days in 50 min → 10 min/day, 10 days left
    proj = b.projected_finish(days[0])
    assert proj == clock[0] + timedelta(minutes=110)
    with pytest.raises(er.DeadlineExceeded, match="projected finish"):
        b.check(days[0])


def test_execute_claim_rejects_inconsistent_modes(tmp_path: Path) -> None:
    claim = er.parse_claim(_claim_payload())
    deps = _deps(FakeEngine())
    arms = {"baseline": {}, "variant": {}}
    part = {k: "x" for k in er.PART_KEYS}
    part.update(arms=arms, notes=[], modes={"conservative": {"baseline": 1},
                                            "optimistic": arms})
    deps.pinned_arms = lambda c, r, d: part
    with pytest.raises(ValueError, match="modes.conservative"):
        er.execute_claim(claim, runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                         deps=deps, catalog_version="v")
    part["modes"] = {"conservative": arms}
    with pytest.raises(ValueError, match="2..16 corners"):
        er.execute_claim(claim, runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                         deps=deps, catalog_version="v")


# ---------------------------------------------------------------------------
# Contract v1.6: fidelity bracket corners
# ---------------------------------------------------------------------------

PESS = "amb=conservative|fill=through|exit=stop_first|agi=max_haircut"
OPT = "amb=optimistic|fill=touch|exit=target_first|agi=off"
PESS_TF = "amb=conservative|fill=through|exit=target_first|agi=max_haircut"


def _v16_deps(eng: Any, **kw: Any) -> er.RunnerDeps:
    from backtest import experiment_catalog as ec  # noqa: PLC0415
    deps = _deps(eng, **kw)
    deps.corners = lambda ov: ec.corner_set(ov, ec.BRACKETED_ENGINE)
    return deps


def test_v16_entry_param_runs_two_extreme_corners(tmp_path: Path) -> None:
    fake, eng = FakeAltAgi(_claim_payload()), FakeEngine()
    dl = er.next_deadline(NIGHT)
    assert er.run_once(fake.client(), runs_dir=tmp_path, deadline=dl,
                       deps=_v16_deps(eng)) == 0
    body = fake.posted("runner-result")[0]
    assert set(body["modes"]) == {PESS, OPT}
    assert body["arms"] == body["modes"][PESS]  # back-compat: all-pessimistic corner
    got = [(r.name, r.params.ambiguity_mode, r.params.fill_mode, r.params.exit_order,
            r.params.agi_sizing) for r in eng.runs]
    assert got == [
        ("experiment-baseline", "conservative", "through", "stop_first", "max_haircut"),
        ("experiment-variant", "conservative", "through", "stop_first", "max_haircut"),
        ("experiment-baseline", "optimistic", "touch", "target_first", "off"),
        ("experiment-variant", "optimistic", "touch", "target_first", "off")]
    pess_cfg = er.build_run_config(None, date(2022, 1, 3), date(2022, 1, 7),
                                   "experiment-baseline",
                                   corner=er.corner_set({"rvol_min": 2.0},
                                                        _bracketed())[0],
                                   account_equity=EQUITY)
    assert body["baseline_digest"] == er.baseline_digest(pess_cfg)
    assert any("fidelity bracket corners" in n for n in body["notes"])
    assert len(list((tmp_path / "baselines").iterdir())) == 2  # one cache per corner


def _bracketed() -> Any:
    from backtest import experiment_catalog as ec  # noqa: PLC0415
    return ec.BRACKETED_ENGINE


def test_v16_exit_param_adds_target_first_corner_and_caches_per_corner(
        tmp_path: Path) -> None:
    eng, dl = FakeEngine(), er.next_deadline(NIGHT)
    first = FakeAltAgi(_claim_payload({"breakeven_at_r": "1.0"}))
    assert er.run_once(first.client(), runs_dir=tmp_path, deadline=dl,
                       deps=_v16_deps(eng)) == 0
    assert set(first.posted("runner-result")[0]["modes"]) == {PESS, OPT, PESS_TF}
    assert len(eng.runs) == 6
    # an entry-param claim reuses the two shared baseline corners
    second = FakeAltAgi(_claim_payload({"top_n": 10}))
    assert er.run_once(second.client(), runs_dir=tmp_path, deadline=dl,
                       deps=_v16_deps(eng)) == 0
    assert [r.name for r in eng.runs[6:]] == ["experiment-variant", "experiment-variant"]
    assert len(list((tmp_path / "baselines").iterdir())) == 3


def test_v16_upfront_estimate_refuses_a_claim_that_cannot_fit(tmp_path: Path) -> None:
    """3 corners x 2 arms x 5 days at 400 s/arm-day = 3.7 h > the 1 h left: refused
    before any engine run (the measured rate is persisted under runs_dir)."""
    (tmp_path / er.RATE_FILE).write_text(json.dumps({"seconds_per_arm_day": 400.0}))
    clock = [datetime(2026, 12, 17, 6, 0, tzinfo=ET)]
    fake, eng = FakeAltAgi(_claim_payload({"breakeven_at_r": "1.0"})), FakeEngine()
    deadline = er.next_deadline(clock[0], is_trading_day=WEEKDAY)
    assert er.run_once(fake.client(), runs_dir=tmp_path, deadline=deadline,
                       deps=_v16_deps(eng, now=clock)) == 1
    err = fake.posted("runner-failure")[0]["error"]
    assert err.startswith("DeadlineExceeded") and "estimated finish" in err
    assert "6 runs x 5 days" in err and eng.runs == []


def test_arm_day_rate_is_measured_and_persisted(tmp_path: Path) -> None:
    clock = [datetime(2026, 12, 17, 1, 0, tzinfo=ET)]
    eng = FakeEngine(clock=clock, tick=timedelta(seconds=30))
    fake = FakeAltAgi(_claim_payload())
    assert er.run_once(fake.client(), runs_dir=tmp_path,
                       deadline=er.next_deadline(clock[0], is_trading_day=WEEKDAY),
                       deps=_v16_deps(eng, now=clock)) == 0
    rate = er.ArmDayRate.load(tmp_path)
    assert rate.seconds_per_arm_day == pytest.approx(30.0)
    assert rate.estimate_seconds(750, 4) == pytest.approx(750 * 4 * 30 * er.PROJECTION_SAFETY)


def test_check_modes_v16_shapes() -> None:
    arms = {"baseline": {"x": 1}, "variant": {"x": 2}}
    er.check_modes({"arms": arms, "modes": {PESS: arms, OPT: {"baseline": {}}}})
    with pytest.raises(ValueError, match=f"modes.{PESS}"):
        er.check_modes({"arms": arms, "modes": {OPT: arms, PESS: {"b": 1}}})
    with pytest.raises(ValueError, match="all-pessimistic corner"):
        er.check_modes({"arms": arms, "modes": {OPT: arms, PESS_TF: arms}})
    with pytest.raises(ValueError, match="invalid corner names"):
        er.check_modes({"arms": arms, "modes": {PESS: arms, "bad name!": arms}})
    with pytest.raises(ValueError, match="2..16"):
        er.check_modes({"arms": arms, "modes": {PESS: arms}})


# ---------------------------------------------------------------------------
# Account scale: live equity source, per-experiment pin, failure reasons
# ---------------------------------------------------------------------------

LIVE_NOW = datetime(2026, 12, 17, 21, 0, tzinfo=ET)  # Thursday evening


def _acct(**kw: Any) -> dict[str, Any]:
    base = {"equity": 101234.567, "status": "ACTIVE", "as_of": "2026-12-17T21:00:00+00:00"}
    base.update(kw)
    return base


def test_parse_account_equity_validates() -> None:
    eq, as_of = er.parse_account_equity(_acct(), LIVE_NOW, WEEKDAY)
    assert eq == Decimal("101234.57") and as_of.startswith("2026-12-17T21:00")
    for bad, msg in ((_acct(status="ACCOUNT_CLOSED"), "not ACTIVE"),
                     (_acct(status=""), "not ACTIVE"), (_acct(status=None), "not ACTIVE"),
                     ({"equity": 1000.0}, "not ACTIVE"),
                     (_acct(equity=0), "not positive"), (_acct(equity="x"), "not a number"),
                     ([], "not an object")):
        with pytest.raises(er.EquityUnavailable, match=msg) as ei:
            er.parse_account_equity(bad, LIVE_NOW, WEEKDAY)
        assert ei.value.failure_text().startswith("equity_unavailable")


def test_fetch_live_equity_reads_the_api_pod_with_the_reader_key(
        monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json=_acct())

    monkeypatch.delenv(er.EQUITY_KEY_ENV, raising=False)
    with pytest.raises(er.EquityUnavailable, match=er.EQUITY_KEY_ENV):
        er.fetch_live_equity(LIVE_NOW, WEEKDAY, transport=httpx.MockTransport(handler))
    monkeypatch.setenv(er.EQUITY_KEY_ENV, "k" * 32)
    monkeypatch.setenv(er.EQUITY_URL_ENV, "http://api.test:18849/")
    eq, _ = er.fetch_live_equity(LIVE_NOW, WEEKDAY, transport=httpx.MockTransport(handler))
    assert eq == Decimal("101234.57")
    assert str(seen[0].url) == "http://api.test:18849/api/v1/live/account"
    assert seen[0].method == "GET" and seen[0].headers["authorization"] == "Bearer " + "k" * 32
    err = httpx.MockTransport(lambda r: httpx.Response(502, json={}))
    with pytest.raises(er.EquityUnavailable, match="HTTP 502"):
        er.fetch_live_equity(LIVE_NOW, WEEKDAY, transport=err)


def test_primary_pins_equity_and_replication_reuses_it(tmp_path: Path) -> None:
    pins = tmp_path / "pins"
    fetched: list[int] = []

    def fetch() -> tuple[Decimal, str]:
        fetched.append(1)
        return Decimal("95000.00"), "2026-12-17T21:00:00+00:00"

    prim = er.parse_claim(_claim_payload(phase="primary"))
    eq, note = er.resolve_account_equity(prim, pin_dir=pins, now=LIVE_NOW,
                                         is_trading_day=WEEKDAY, fetch=fetch)
    assert eq == Decimal("95000.00") and "compounding off" in note
    rep = er.parse_claim(_claim_payload())
    eq2, _ = er.resolve_account_equity(rep, pin_dir=pins, now=LIVE_NOW,
                                       is_trading_day=WEEKDAY, fetch=fetch)
    assert eq2 == eq and fetched == [1]  # reused, never re-fetched
    other = er.parse_claim(_claim_payload(experiment={"experiment_id": "exp-2",
                                                      "hypothesis": "h"}))
    with pytest.raises(er.EquityPinMissing):
        er.resolve_account_equity(other, pin_dir=pins, now=LIVE_NOW,
                                  is_trading_day=WEEKDAY, fetch=fetch)


def test_replication_without_equity_pin_posts_reasoned_failure(tmp_path: Path) -> None:
    eng = FakeEngine()
    deps = _deps(eng)
    empty = tmp_path / "no-pins"
    deps.equity_pin_dir = lambda: empty
    fake = FakeAltAgi(_claim_payload())
    assert er.run_once(fake.client(), runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                       deps=deps) == 1
    assert fake.posted("runner-failure")[0]["error"].startswith("equity_pin_missing")
    assert eng.runs == []


def test_primary_with_unavailable_equity_fails_closed(tmp_path: Path) -> None:
    eng = FakeEngine()
    deps = _deps(eng)
    deps.equity_pin_dir = lambda: tmp_path / "pins"

    def down(now: datetime, itd: Any) -> tuple[Decimal, str]:
        raise er.EquityUnavailable("api pod unreachable: ConnectError")

    deps.fetch_equity = down
    fake = FakeAltAgi(_claim_payload(phase="primary"))
    assert er.run_once(fake.client(), runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                       deps=deps) == 1
    err = fake.posted("runner-failure")[0]["error"]
    assert err.startswith("equity_unavailable") and "100000" not in err
    assert eng.runs == [] and not (tmp_path / "pins").exists()


def test_primary_pins_then_posts_equity_note(tmp_path: Path) -> None:
    eng = FakeEngine()
    deps = _deps(eng)
    deps.equity_pin_dir = lambda: tmp_path / "pins"
    fake = FakeAltAgi(_claim_payload(phase="primary"))
    assert er.run_once(fake.client(), runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                       deps=deps) == 0
    pin = json.loads((tmp_path / "pins" / "exp-1.json").read_text())
    assert Decimal(pin["equity"]) == EQUITY
    assert all(r.initial_equity == EQUITY and r.compounding is False for r in eng.runs)
    notes = fake.posted("runner-result")[0]["notes"]
    assert any(f"account equity {EQUITY} pinned" in n for n in notes)


def test_compute_arms_refuses_a_claim_without_equity(tmp_path: Path) -> None:
    claim = er.parse_claim(_claim_payload())
    with pytest.raises(er.EquityPinMissing):
        er.compute_arms(claim, runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                        deps=_deps(FakeEngine()),
                        catalog_version=build_catalog()["catalog_version"])


def test_window_too_long_is_a_machine_readable_failure(tmp_path: Path) -> None:
    """Even a full night (20:05 -> 07:00, 10.9 h) cannot fit 6 runs x 5 days at 2 h per
    arm-day: reason window_too_long with the estimate, no engine run."""
    (tmp_path / er.RATE_FILE).write_text(json.dumps({"seconds_per_arm_day": 7200.0}))
    fake, eng = FakeAltAgi(_claim_payload({"breakeven_at_r": "1.0"})), FakeEngine()
    assert er.run_once(fake.client(), runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                       deps=_v16_deps(eng)) == 1
    err = fake.posted("runner-failure")[0]["error"]
    assert err.startswith("window_too_long estimated_hours=66.00 available_hours=")
    assert eng.runs == []
