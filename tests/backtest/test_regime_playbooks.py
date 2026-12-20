"""Regime playbooks: per-session parameters in the engine, catalog validation, runner
measurement on regime sessions only, promotion edits and the live per-session apply."""
from __future__ import annotations

import dataclasses as dc
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from backtest import experiment_catalog as cat
from backtest.config import config_hash, production
from backtest.regime import regime_flags

D1, D2, D3 = date(2022, 1, 3), date(2022, 1, 4), date(2022, 1, 5)


# ── regime flags ─────────────────────────────────────────────────────────────

def test_regime_flags_point_in_time() -> None:
    start = date(2021, 1, 1)
    spy = [(start + timedelta(days=i), 100.0) for i in range(300)]
    spy[-1] = (spy[-1][0], 90.0)                       # last close below the 200-day mean
    vixy = [(date(2022, 1, 1), 10.0), (date(2022, 1, 2), 11.0)]   # +10 %

    def loader(sym: str, s: date, e: date) -> list[tuple[date, float]]:
        return spy if sym == "SPY" else vixy

    after = spy[-1][0] + timedelta(days=1)
    f = regime_flags(after, after, [after, spy[-1][0]], loader=loader)
    assert f[after] == {"spy_below_sma200": True, "vix_stress": False}
    assert f[spy[-1][0]]["spy_below_sma200"] is False  # the drop is not known that day
    f2 = regime_flags(D1, D1, [date(2022, 1, 3)], loader=loader)
    assert f2[date(2022, 1, 3)]["vix_stress"] is True


# ── engine: playbook values only on regime sessions ──────────────────────────

def _base(**kw: Any):
    base = production(start=D1, end=D3)
    return dc.replace(base, params=dc.replace(base.params, macro_blackout=False,
                                              bear_regime_reduction=False,
                                              vix_stress_reduction=False, rs_filter=False), **kw)


def test_engine_applies_playbook_per_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import backtest.engine as eng
    import backtest.regime as reg
    seen: dict[str, int] = {}

    def fake_day(**kw: Any) -> Any:
        from backtest.live_entry import DayCounters
        seen[kw["d"].isoformat()] = kw["config"].params.eod_exit_min_before_close
        return [], DayCounters(), 0

    monkeypatch.setattr(eng, "_run_day_production", fake_day)
    monkeypatch.setattr(eng, "_load_minute_bars", lambda d: [{"symbol": "X"}])
    monkeypatch.setattr(reg, "regime_flags", lambda s, e, days, loader=None: {
        d: {"spy_below_sma200": d == D2, "vix_stress": False} for d in days})
    cfg = _base(playbook_when="spy_below_sma200", playbook_set=(("eod_exit_min_before_close", 25),))
    eng.run_backtest(cfg, tmp_path / "pb", candidate_fn=lambda d, p: [object()])
    base_eod = production().params.eod_exit_min_before_close
    assert seen == {D1.isoformat(): base_eod, D2.isoformat(): 25, D3.isoformat(): base_eod}
    seen.clear()
    eng.run_backtest(_base(), tmp_path / "plain", candidate_fn=lambda d, p: [object()])
    assert set(seen.values()) == {base_eod}


def test_config_hash_unchanged_without_playbook() -> None:
    base = production(start=D1, end=D3)
    doc = dc.asdict(base)
    assert "playbook_when" in doc
    with_pb = dc.replace(base, playbook_when="vix_stress", playbook_set=(("breakeven_at_r", Decimal("1.0")),))
    assert config_hash(base) != config_hash(with_pb)
    # the hash of a playbook-free config ignores the new fields entirely
    import hashlib
    import json

    from backtest.config import _decimal_default
    doc.pop("playbook_when")
    doc.pop("playbook_set")
    legacy = hashlib.sha256(json.dumps(doc, default=_decimal_default, sort_keys=True).encode()).hexdigest()
    assert config_hash(base) == legacy


# ── catalog ──────────────────────────────────────────────────────────────────

def test_catalog_publishes_playbook_block_in_version() -> None:
    doc = cat.build_catalog()
    pb = doc["playbook"]
    assert [c["name"] for c in pb["conditions"]] == ["spy_below_sma200", "vix_stress"]
    assert pb["params"] == ["entry_cutoff_min_before_close", "eod_exit_min_before_close", "breakeven_at_r"]
    without = {k: v for k, v in doc.items() if k != "playbook"}
    assert cat.catalog_version(without) != doc["catalog_version"]


def test_playbook_absent_on_engine_without_support() -> None:
    f = dc.replace(cat.BRACKETED_ENGINE, playbooks=False)
    assert cat.playbook_block(features=f) is None and cat.playbook_params(features=f) == []


@pytest.mark.parametrize("pb,fragment", [
    ({"when": "full_moon", "set": {"eod_exit_min_before_close": 25}}, "playbook.when"),
    ({"when": "vix_stress", "set": {}}, "1-3 parameters"),
    ({"when": "vix_stress", "set": {"top_n": 10}}, "not a playbook parameter"),
    ({"when": "vix_stress", "set": {"eod_exit_min_before_close": 99}}, "<= 30"),
    ({"when": "vix_stress", "set": {"breakeven_at_r": "7.5"}}, "must be one of"),
    ({"when": "vix_stress"}, "playbook must be"),
    ({"when": "vix_stress", "set": {"eod_exit_min_before_close": 25}, "x": 1}, "playbook must be"),
])
def test_validate_playbook_rejects(pb: dict, fragment: str) -> None:
    when, values, errors = cat.validate_playbook(pb)
    assert errors and any(fragment in e for e in errors) and values == {}


def test_validate_playbook_and_run_config() -> None:
    pb = {"when": "spy_below_sma200", "set": {"eod_exit_min_before_close": 25, "breakeven_at_r": "1.0"}}
    when, values, errors = cat.validate_playbook(pb)
    assert errors == [] and when == "spy_below_sma200"
    assert values == {"eod_exit_min_before_close": 25, "breakeven_at_r": Decimal("1.0")}
    cfg = cat.build_run_config(None, D1, D3, "v", playbook=pb)
    assert cfg.playbook_when == "spy_below_sma200"
    assert dict(cfg.playbook_set) == values
    assert cfg.params == cat.build_run_config(None, D1, D3, "b").params  # base params untouched
    with pytest.raises(ValueError, match="empty overrides"):
        cat.build_run_config({"top_n": 10}, D1, D3, "v", playbook=pb)


# ── runner: both arms measured on regime sessions only ───────────────────────

def test_parse_claim_playbook() -> None:
    from backtest.experiment_runner import ClaimError, parse_claim
    payload = {"experiment_id": "exp-pb1", "claim_id": "c1", "phase": "primary",
               "variant": {"overrides": {}, "playbook": {"when": "vix_stress",
                                                         "set": {"eod_exit_min_before_close": 25}}},
               "window": {"start": "2020-03-02", "end": "2023-02-28"}}
    c = parse_claim(payload)
    assert c.playbook == {"when": "vix_stress", "set": {"eod_exit_min_before_close": 25}}
    bad = {**payload, "variant": {"overrides": {"top_n": 10}, "playbook": payload["variant"]["playbook"]}}
    with pytest.raises(ClaimError):
        parse_claim(bad)
    fwd = {**payload, "phase": "forward"}
    assert parse_claim(fwd).baseline_overrides is None


def test_compute_arms_measures_regime_sessions_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import backtest.experiment_runner as er
    import backtest.regime as reg
    from backtest.engine import DayResult

    regime = {D2}
    monkeypatch.setattr(reg, "regime_flags", lambda s, e, days, loader=None: {
        d: {"spy_below_sma200": False, "vix_stress": d in regime} for d in days})
    ran: list[Any] = []

    def fake_engine(cfg: Any, out_dir: Path, candidate_fn: Any = None) -> list[Any]:
        ran.append(cfg)
        return [DayResult(date=d.isoformat()) for d in (D1, D2, D3)]

    claim = er.Claim(experiment_id="exp-pb2", claim_id="c", phase="primary", start=D1, end=D3,
                     in_sample_end=D2, oos_start=D3, overrides={}, catalog_version=None,
                     account_equity=Decimal("100000"),
                     playbook={"when": "vix_stress", "set": {"eod_exit_min_before_close": 25}})
    captured: dict[str, Any] = {}
    real_arm_metrics = er.arm_metrics

    def spy_arm_metrics(days: list[Any], c: Any, is_td: Any = None) -> Any:
        captured.setdefault("dates", []).append([dr.date for dr in days])
        captured.setdefault("td", []).append([d for d in (D1, D2, D3) if is_td(d)])
        return real_arm_metrics(days, c, is_td)

    monkeypatch.setattr(er.arms, "arm_metrics", spy_arm_metrics)   # called in arms.compute_arms
    deps = er.RunnerDeps()
    deps = dc.replace(deps, engine=fake_engine, base_candidates=lambda d, p: [],
                      minute_symbols=None, engine_ref=lambda: "a" * 40, data_digest=lambda: None,
                      engine_digest=lambda d: "b" * 64, is_trading_day=lambda d: d.weekday() < 5,
                      corners=lambda ov: ())
    part = er.compute_arms(claim, runs_dir=tmp_path, deadline=er.datetime.max.replace(tzinfo=er.ET),
                           deps=deps, catalog_version=cat.build_catalog()["catalog_version"],
                           require_clean=False)
    # trades come only from regime sessions, but `daily` lists EVERY trading day (the
    # result contract; alt-agi rejects a partial list) with zero trades off-regime
    assert captured["dates"][0] == [D2.isoformat()]
    assert captured["td"][0] == [d for d in (D1, D2, D3) if d.weekday() < 5]
    for arm in ("baseline", "variant"):
        for seg in ("full", "in_sample", "out_of_sample"):
            lo, hi = {"full": (D1, D3), "in_sample": (D1, D2), "out_of_sample": (D3, D3)}[seg]
            daily = part["arms"][arm][seg]["daily"]
            want = [d.isoformat() for d in (D1, D2, D3) if lo <= d <= hi and d.weekday() < 5]
            assert [x["date"] for x in daily] == want
    assert any("regime playbook vix_stress" in n for n in part["notes"])
    variant_cfg = [c for c in ran if c.playbook_when]
    assert variant_cfg and variant_cfg[0].playbook_when == "vix_stress"


# ── promotion / revert ───────────────────────────────────────────────────────

PB = {"when": "spy_below_sma200", "set": {"eod_exit_min_before_close": 25, "breakeven_at_r": "1.0"}}
REPO = Path(__file__).resolve().parents[2]


def test_plan_playbook_edits_round_trip_and_refusals() -> None:
    orig = (REPO / cat.PLAYBOOK_FILE).read_text()
    edits = cat.plan_playbook_edits(PB, lambda p: orig)
    new = edits[cat.PLAYBOOK_FILE]
    changed = [(a, b) for a, b in zip(orig.splitlines(), new.splitlines(), strict=True) if a != b]
    assert len(changed) == 1 and len(orig.splitlines()) == len(new.splitlines())
    assert '"spy_below_sma200": {"breakeven_at_r": "1.0", "eod_liquidation_min_before_close": 25}' in changed[0][1]
    assert changed[0][1].rstrip().endswith("# noqa: E501 — one line: promotion edits it")
    # a second playbook for the same condition needs a human
    with pytest.raises(cat.PromotionError, match="already has"):
        cat.plan_playbook_edits(PB, lambda p: new)
    # a different condition merges
    both = cat.plan_playbook_edits({"when": "vix_stress", "set": {"breakeven_at_r": "0.5"}},
                                   lambda p: new)[cat.PLAYBOOK_FILE]
    assert '"vix_stress": {"breakeven_at_r": "0.5"}' in both
    # revert is the exact inverse; drift is refused
    assert cat.plan_playbook_revert(PB, lambda p: new)[cat.PLAYBOOK_FILE] == orig
    with pytest.raises(cat.PromotionError, match="revert by hand"):
        cat.plan_playbook_revert({**PB, "set": {"eod_exit_min_before_close": 20}}, lambda p: new)
    with pytest.raises(cat.PromotionError):
        cat.plan_playbook_edits({"when": "spy_below_sma200", "set": {"top_n": 10}}, lambda p: orig)


def test_promoter_opens_playbook_pr(tmp_path: Path) -> None:
    import json
    from collections.abc import Sequence

    import httpx

    from backtest import experiment_runner as er
    from backtest.experiment_promoter import MARKER, Promoter

    pushed: dict[str, str] = {}
    state: dict[str, Any] = {}

    def shell(cmd: Sequence[str], cwd: Path | None = None) -> str:
        c = list(cmd)
        if c[:3] == ["gh", "pr", "list"]:
            return "[]"
        if c[:3] == ["gh", "pr", "create"]:
            pushed["__body__"] = Path(c[c.index("--body-file") + 1]).read_text()
            return "https://github.com/rrbanda/alt-backend/pull/950\n"
        if "worktree" in c and "add" in c:
            wt = Path(c[-2])
            state["wt"] = wt
            (wt / cat.PLAYBOOK_FILE).parent.mkdir(parents=True, exist_ok=True)
            (wt / cat.PLAYBOOK_FILE).write_text((REPO / cat.PLAYBOOK_FILE).read_text())
        if "commit" in c:
            pushed[cat.PLAYBOOK_FILE] = (state["wt"] / cat.PLAYBOOK_FILE).read_text()
        return ""

    item = {"experiment_id": "exp-pb9", "status": "PROMOTABLE",
            "variant": {"overrides": {}, "playbook": PB, "catalog_version": "v"},
            "primary_result": {}, "replication_result": {}}
    calls: list[Any] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path))
        if req.url.path == "/v1/experiments/promotions":
            return httpx.Response(200, json={"items": [item]})
        if req.url.path.endswith("/proof"):
            return httpx.Response(200, text="<!-- alt-agi-proof-card: exp-pb9 sha256:x -->\n## Proof card\n")
        return httpx.Response(200, json={"ok": True})

    client = er.AltAgiClient("http://agi", "tok", transport=httpx.MockTransport(handler))
    assert Promoter(client=client, run=shell, repo_dir=REPO).run_all() == 0
    assert '"regime_playbooks": ({"spy_below_sma200":' in pushed[cat.PLAYBOOK_FILE]
    body = pushed["__body__"]
    assert f"{MARKER}: exp-pb9" in body and "regime playbook" in body
    assert "`eod_liquidation_min_before_close`" in body and "`spy_below_sma200`" in body
    assert ("POST", "/v1/experiments/exp-pb9/promotion-pr") in calls
    assert json.loads(json.dumps(item))  # item untouched / serialisable


def test_daily_closes_merge_regime_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import pandas as pd

    import backtest.cache as cache
    import backtest.engine as eng
    monkeypatch.setattr(cache, "DATA_ROOT", tmp_path)
    (tmp_path / "daily").mkdir()
    (tmp_path / "daily_regime").mkdir()
    pd.DataFrame([{"symbol": "SPY", "date": "2016-01-04", "close": 200.0},
                  {"symbol": "QQQ", "date": "2016-01-04", "close": 100.0}]).to_parquet(
        tmp_path / "daily" / "2016.parquet")
    pd.DataFrame([{"symbol": "SPY", "date": "2015-03-02", "close": 210.0},
                  {"symbol": "SPY", "date": "2016-01-04", "close": 999.0},      # daily/ wins
                  {"symbol": "SPY", "date": "2030-01-02", "close": 1.0}]).to_parquet(  # after end
        tmp_path / "daily_regime" / "SPY.parquet")
    out = eng._daily_closes("SPY", date(2016, 1, 4), date(2016, 12, 30))
    assert out == [(date(2015, 3, 2), 210.0), (date(2016, 1, 4), 200.0)]
    assert eng._daily_closes("QQQ", date(2016, 1, 4), date(2016, 12, 30)) == [(date(2016, 1, 4), 100.0)]


def test_download_regime_daily(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import pandas as pd

    import backtest.download as dl

    monkeypatch.setattr(dl, "REGIME_DAILY_DIR", tmp_path / "daily_regime")
    calls: list[dict] = []

    def fake_bars(client, batch, counter=None, **kw):
        calls.append({"batch": batch, **kw})
        if counter is not None:
            counter[0] += 1
        return {s: [{"t": "2014-06-02T04:00:00Z", "c": 100.0}, {"t": "2014-06-03T04:00:00Z", "c": 101.0}]
                for s in batch}

    monkeypatch.setattr(dl, "get_bars_resilient", fake_bars)

    class M:
        done: list = []

        def is_complete(self, *a):
            return False

        def mark_complete(self, *a, **k):
            self.done.append(a)

    m = M()
    dl.download_regime_daily(object(), m, end=date(2023, 2, 28))
    assert calls[0]["batch"] == ["SPY", "VIXY"] and calls[0]["timeframe"] == "1Day"
    assert calls[0]["start"] == "2014-06-01"
    df = pd.read_parquet(tmp_path / "daily_regime" / "SPY.parquet")
    assert list(df["close"]) == [100.0, 101.0] and m.done


def test_yahoo_daily_closes_parses_split_adjusted_close() -> None:
    import backtest.download as dl

    def fake_get(url, params):
        assert "SPY" in url and params["interval"] == "1d"
        return {"chart": {"result": [{"timestamp": [1420209000, 1420468200],     # 2015-01-02/05 09:30 ET
                                      "indicators": {"quote": [{"close": [205.43, None]}],
                                                     "adjclose": [{"adjclose": [180.0, 179.0]}]}}]}}
    out = dl.yahoo_daily_closes("SPY", date(2015, 1, 1), date(2016, 1, 4), get=fake_get)
    assert out == [("2015-01-02", 205.43)]


def test_promoted_playbook_declares_fidelity_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.research import alt_orb
    assert all(g["id"] != "promoted_playbooks" for g in cat.fidelity_gaps())
    monkeypatch.setitem(alt_orb.RULE_MANIFEST, "regime_playbooks",
                        ({"vix_stress": {"breakeven_at_r": "1.0"}}, "ALT_ADAPTATION"))
    gaps = {g["id"]: g for g in cat.fidelity_gaps()}
    assert "promoted_playbooks" in gaps and "breakeven_at_r" in gaps["promoted_playbooks"]["affects"]
    fid = cat.fidelity()
    assert not cat.param_fidelity_ok("breakeven_at_r", fid)
    assert cat.playbook_params(fid) == []          # no further playbook on top of a promoted one
