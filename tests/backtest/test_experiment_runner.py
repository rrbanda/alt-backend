"""Experiment runner: split metrics, claim parsing, runner flow against a fake alt-agi."""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from backtest import experiment_runner as er
from backtest.experiment_catalog import build_catalog

ET = er.ET
NIGHT = datetime(2026, 12, 16, 20, 5, tzinfo=ET)  # Wednesday evening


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


def test_next_deadline() -> None:
    assert er.next_deadline(NIGHT) == datetime(2026, 12, 17, 7, 0, tzinfo=ET)
    early = datetime(2026, 12, 17, 5, 0, tzinfo=ET)
    assert er.next_deadline(early) == datetime(2026, 12, 17, 7, 0, tzinfo=ET)
    assert er.next_deadline(NIGHT, max_hours=2) == NIGHT + timedelta(hours=2)


def test_split_dates_70_30() -> None:
    ise, oss = er.split_dates(date(2022, 1, 3), date(2022, 1, 14))  # 10 trading days
    assert (ise, oss) == (date(2022, 1, 11), date(2022, 1, 12))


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

    def handler(self, req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else None
        assert req.headers["authorization"] == "Bearer s3cret"
        self.calls.append((req.method, req.url.path, body))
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
                day = _day(d.isoformat(), eq, [r] * len(cands))
                eq = float(day.equity_end)
                days.append(day)
            d += timedelta(days=1)
        return days


def _deps(engine: Any, now: datetime | list[datetime] = NIGHT, ref: str = "abc123",
          digest: str | None = "d1") -> er.RunnerDeps:
    clock = now if isinstance(now, list) else [now]
    return er.RunnerDeps(
        engine=engine,
        base_candidates=lambda d, p: [SimpleNamespace(symbol="AAA"), SimpleNamespace(symbol="BBB")],
        minute_symbols=lambda d: {"AAA"},
        now=lambda: clock[0], engine_ref=lambda: ref, data_digest=lambda: digest,
        is_trading_day=lambda d: d.weekday() < 5,
    )


def test_runner_posts_result(tmp_path: Path) -> None:
    fake = FakeAltAgi(_claim_payload())
    eng = FakeEngine()
    rc = er.run_once(fake.client(), runs_dir=tmp_path, deadline=er.next_deadline(NIGHT),
                     deps=_deps(eng))
    assert rc == 0
    assert [c[1] for c in fake.calls] == [
        "/v1/experiments/catalog", "/v1/experiments/claim",
        "/v1/experiments/exp-1/runner-result"]
    assert fake.calls[0][0] == "PUT" and fake.calls[0][2]["engine_ref"] == "abc123"
    body = fake.posted("runner-result")[0]
    assert body["claim_id"] == "clm-1" and body["phase"] == "replication"
    assert body["label"] == "BAR_MODELED" and body["engine_ref"] == "abc123"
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
    clock = [datetime(2026, 12, 17, 6, 58, tzinfo=ET)]
    eng = FakeEngine(clock=clock, tick=timedelta(minutes=1))
    fake = FakeAltAgi(_claim_payload())
    deadline = er.next_deadline(clock[0])  # 07:00 the same morning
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


def test_baseline_not_cached_when_engine_dirty(tmp_path: Path) -> None:
    eng = FakeEngine()
    deps = _deps(eng, ref="abc-dirty")
    dl = er.next_deadline(NIGHT)
    for _ in range(2):
        er.run_once(FakeAltAgi(_claim_payload()).client(), runs_dir=tmp_path,
                    deadline=dl, deps=deps)
    assert [r.name for r in eng.runs].count("experiment-baseline") == 2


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
