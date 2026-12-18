"""Experiment catalog: validity, stability, override validation, promotion mapping."""
from __future__ import annotations

import dataclasses
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

import backtest.experiment_catalog as ec
from backtest.config import StrategyParams, production
from backtest.experiment_catalog import (
    BRACKETED_ENGINE,
    LEGACY_ENGINE,
    LIVE_ENTRY_ENGINE,
    PARAM_SPECS,
    PROMOTION_MAP,
    SPECS_BY_NAME,
    PromotionError,
    build_catalog,
    build_run_config,
    catalog_version,
    current_values,
    fidelity_gaps,
    not_backtestable,
    plan_edits,
    validate_overrides,
)

REPO = Path(__file__).resolve().parents[2]
TYPES = {"float", "int", "bool", "enum", "time_range|null"}


@pytest.fixture(autouse=True)
def _legacy_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    """Most tests pin the legacy (pre-live-entry) engine so they hold on either engine;
    tests of the live-entry engine re-pin with ``_pin``."""
    _pin(monkeypatch, LEGACY_ENGINE)


def _pin(monkeypatch: pytest.MonkeyPatch, features: ec.EngineFeatures) -> None:
    monkeypatch.setattr(ec, "engine_features", lambda: features)


def test_catalog_entries_are_valid() -> None:
    cat = build_catalog("abc")
    fields = {f.name for f in dataclasses.fields(StrategyParams)}
    assert cat["base_preset"] == "production" and cat["engine_ref"] == "abc"
    assert cat["data_window"] == {"start": "2016-01-04", "end": "2023-02-28"}
    names = [p["name"] for p in cat["params"]]
    assert len(names) == len(set(names))
    for p in cat["params"]:
        assert p["name"] in fields
        assert p["type"] in TYPES
        assert p["description"]
        if p["type"] in ("float", "int"):
            assert p["min"] <= p["current"] <= p["max"], p["name"]
        if p["type"] == "time_range|null":
            assert {"min", "max", "max_minutes"} <= set(p), p["name"]
        if p["type"] == "enum":
            assert p["current"] in p["choices"]
        # current itself is never a valid override, every other bound is
        _, errs = validate_overrides({p["name"]: p["current"]})
        assert errs and "equals the current" in errs[0]
    assert cat["not_backtestable"] == list(not_backtestable())


def test_catalog_current_matches_production_preset() -> None:
    params = production().params
    cur = current_values()
    assert cur["rvol_min"] == float(params.rvol_min)
    assert cur["top_n"] == params.top_n
    assert cur["dead_zone"] == (list(params.dead_zone) if params.dead_zone else None)
    assert cur["dead_zone"] is None  # removed from live 2026-12-01
    assert cur["breakeven_at_r"] == "none"
    assert cur["profit_target_r"] == "none"


def test_catalog_version_is_stable_and_content_addressed() -> None:
    a, b = build_catalog("ref-1"), build_catalog("ref-2")
    assert a["catalog_version"] == b["catalog_version"]  # engine_ref excluded
    assert len(a["catalog_version"]) == 64
    changed = dict(a)
    changed["params"] = [dict(p) for p in a["params"]]
    changed["params"][0]["max"] = 99
    assert catalog_version(changed) != a["catalog_version"]


def test_data_coverage_bounds() -> None:
    # minute cache = RVOL>=1 top-40 → never below 1.0 / above 20
    assert SPECS_BY_NAME["rvol_min"].min == 1.0
    assert SPECS_BY_NAME["top_n"].max == 20
    assert SPECS_BY_NAME["min_open_price"].min == 5.0
    for excluded in ("macro_blackout", "bear_regime_reduction", "allow_short",
                     "max_portfolio_risk", "entry_mode", "include_etf_floor"):
        assert excluded not in SPECS_BY_NAME


@pytest.mark.parametrize("overrides,fragment", [
    ({}, "need 1-3"),
    ({"rvol_min": 1.5, "top_n": 10, "eod_exit_min_before_close": 10,
      "entry_cutoff_min_before_close": 60}, "need 1-3"),
    ({"bogus": 1}, "not in the catalog"),
    ({"rvol_min": 0.5}, ">= 1.0"),
    ({"rvol_min": 9.0}, "<= 5.0"),
    ({"rvol_min": "1.5"}, "must be a number"),
    ({"rvol_min": float("nan")}, "finite"),
    ({"top_n": 10.5}, "integer"),
    ({"top_n": True}, "integer"),
    ({"top_n": 25}, "<= 20"),
    ({"breakeven_at_r": "0.75"}, "one of"),
    ({"dead_zone": ["10:30", "10:00"]}, "start < end"),
    ({"dead_zone": ["09:00", "09:40"]}, "09:35"),
    ({"dead_zone": ["10:00", "13:00"]}, "at most 120"),
    ({"dead_zone": ["10", "11"]}, "HH:MM"),
    ({"dead_zone": None}, "equals the current"),
    ({"breakeven_at_r": "none"}, "equals the current"),
    ({"profit_target_r": "none"}, "equals the current"),
    ({"stop_mode": "atr_fraction"}, "not in the catalog"),
    ({"risk_per_trade": 0.005}, "not in the catalog"),
    ("rvol_min", "object"),
])
def test_override_validation_rejects(overrides: object, fragment: str) -> None:
    values, errs = validate_overrides(overrides)
    assert values == {}
    assert any(fragment in e for e in errs), errs


def test_override_validation_accepts_and_converts() -> None:
    values, errs = validate_overrides(
        {"rvol_min": 1.5, "breakeven_at_r": "1.0", "profit_target_r": "2.0"})
    assert errs == []
    assert values == {"rvol_min": Decimal("1.5"), "breakeven_at_r": Decimal("1.0"),
                      "profit_target_r": Decimal("2.0")}
    values, errs = validate_overrides({"rvol_min": 2, "dead_zone": ["11:00", "11:30"]})
    assert errs == [] and values["dead_zone"] == ("11:00", "11:30")


def test_build_run_config_applies_and_revalidates() -> None:
    cfg = build_run_config({"top_n": 10, "profit_target_r": "2.0"},
                           date(2022, 1, 3), date(2022, 1, 7), "v")
    base = production(start=date(2022, 1, 3), end=date(2022, 1, 7))
    assert cfg.params.top_n == 10 and cfg.params.profit_target_r == Decimal("2.0")
    assert dataclasses.replace(cfg.params, top_n=base.params.top_n,
                               profit_target_r=base.params.profit_target_r) == base.params
    assert build_run_config(None, date(2022, 1, 3), date(2022, 1, 7), "b").params == base.params
    with pytest.raises(ValueError, match="invalid overrides"):
        build_run_config({"top_n": 99}, date(2022, 1, 3), date(2022, 1, 7), "v")


# ---------------------------------------------------------------------------
# promotion mapping
# ---------------------------------------------------------------------------


def test_promotion_map_covers_catalog() -> None:
    assert set(PROMOTION_MAP) == {s.name for s in PARAM_SPECS}
    for name, promo in PROMOTION_MAP.items():
        assert bool(promo.locations) != bool(promo.unmapped_reason), name


@pytest.mark.parametrize("name", [n for n, p in PROMOTION_MAP.items() if p.locations])
def test_promotion_locations_match_repo_once_with_current_value(name: str) -> None:
    """Drift detector: every mapped location exists exactly once in this checkout and
    holds the catalog's current value (so promote edits the real production value)."""
    spec = SPECS_BY_NAME[name]
    cur = current_values()[name]
    if spec.choices:
        new = next(c for c in spec.choices if c != cur)
    else:
        lo, hi = spec.min, spec.max
        assert lo is not None and hi is not None
        new = hi if cur != hi else lo
    edits = plan_edits({name: new}, lambda p: (REPO / p).read_text())
    assert {loc.file for loc in PROMOTION_MAP[name].locations} == set(edits)


FIXTURE_ALT_ORB = '''RULE_MANIFEST = {
    "rvol_threshold": (
        Decimal("1.0"),
        PUBLISHED_RULE,
    ),
    "candidate_count": (20, PUBLISHED_RULE),
    "universe_price_min": (Decimal("5"), PUBLISHED_RULE),
}
'''
FIXTURE_COLLECTION = "def f(c):\n    top20 = candidates_raw[:20]\n    return top20\n"


def _reader(files: dict[str, str]):  # type: ignore[no-untyped-def]
    def read(path: str) -> str:
        if path not in files:
            raise FileNotFoundError(path)
        return files[path]
    return read


def test_plan_edits_minimal_textual_change() -> None:
    files = {"app/research/alt_orb.py": FIXTURE_ALT_ORB,
             "app/orb_or_collection.py": FIXTURE_COLLECTION}
    edits = plan_edits({"top_n": 15, "min_open_price": 10.0}, _reader(files))
    ao = edits["app/research/alt_orb.py"]
    assert '"candidate_count": (15, PUBLISHED_RULE)' in ao
    assert '"universe_price_min": (Decimal("10.0")' in ao
    assert set(edits) == {"app/research/alt_orb.py", "app/orb_or_collection.py"}
    assert "candidates_raw[:15]" in edits["app/orb_or_collection.py"]
    # nothing but the two value lines changed
    diff = [a for a, b in zip(ao.splitlines(), FIXTURE_ALT_ORB.splitlines(), strict=True) if a != b]
    assert len(diff) == 2 and len(ao.splitlines()) == len(FIXTURE_ALT_ORB.splitlines())


def test_plan_edits_fails_safe() -> None:
    files = {"app/research/alt_orb.py": FIXTURE_ALT_ORB,
             "app/orb_or_collection.py": FIXTURE_COLLECTION}
    with pytest.raises(PromotionError, match="no automatic promotion"):
        plan_edits({"profit_target_r": "2.0"}, _reader(files))
    with pytest.raises(PromotionError, match="not in the catalog"):
        plan_edits({"risk_per_trade": 0.004}, _reader(files))
    with pytest.raises(PromotionError, match="cannot read"):
        plan_edits({"top_n": 10}, _reader({"app/research/alt_orb.py": FIXTURE_ALT_ORB}))
    drifted = dict(files, **{"app/research/alt_orb.py": FIXTURE_ALT_ORB.replace(
        'Decimal("5")', 'Decimal("6")')})
    with pytest.raises(PromotionError, match="drifted"):
        plan_edits({"min_open_price": 10.0}, _reader(drifted))
    # rvol_threshold also drives the unmodelled premarket scan filter → never promoted
    with pytest.raises(PromotionError, match="premarket"):
        plan_edits({"rvol_min": 1.5}, _reader(files))
    doubled = dict(files, **{"app/orb_or_collection.py": FIXTURE_COLLECTION * 2})
    with pytest.raises(PromotionError, match="matched 2 times"):
        plan_edits({"top_n": 10}, _reader(doubled))
    with pytest.raises(PromotionError, match="<= 20"):
        plan_edits({"top_n": 30}, _reader(files))


def test_fidelity_legacy_engine_lists_entry_gaps() -> None:
    cat = build_catalog()
    gaps = [g["description"] for g in fidelity_gaps(LEGACY_ENGINE)]
    assert cat["fidelity"] == {"status": "partial", "gaps": fidelity_gaps(LEGACY_ENGINE)}
    # pre-v1.6 engines: nothing is bracketed, every gap blocks every parameter
    assert all(g["affects"] == "all" for g in cat["fidelity"]["gaps"])
    assert not any(p["fidelity_ok"] for p in cat["params"])
    for kw in ("retest", "rs_filter", "2026-2027", "sma200", "entry_limit", "ETF floor",
               "daily loss", "exit intra-bar", "universe", "alt-agi sizing"):
        assert any(kw in g for g in gaps), kw


def test_fidelity_live_entry_engine_drops_closed_gaps(monkeypatch: pytest.MonkeyPatch) -> None:
    legacy = build_catalog()
    _pin(monkeypatch, LIVE_ENTRY_ENGINE)
    cat = build_catalog()
    assert cat["fidelity"]["gaps"] == fidelity_gaps(LIVE_ENTRY_ENGINE)
    gaps = [g["description"] for g in cat["fidelity"]["gaps"]]
    assert cat["fidelity"]["status"] == "partial"  # biasing gaps remain
    # the six gaps the live-parity entry path closed are gone
    for closed in ("bar open on a gap through", "not applied by the engine", "2026-2027",
                   "no sma200 column", "sizes from OR_high", "backtest sizes at OR_high"):
        assert not any(closed in g for g in gaps), closed
    # each remaining difference that can bias the paired R comparison is listed
    for kw in ("queue position", "09:35:30", "daily loss", "exit intra-bar", "universe",
               "alt-agi sizing"):
        assert any(kw in g for g in gaps), kw
    assert not any("no ambiguity_mode" in g for g in gaps)
    nb = cat["not_backtestable"]
    assert any("ambiguity_mode conservative AND optimistic" in n for n in nb)
    assert any(n.startswith("dead_zone: the live-parity entry path") for n in nb)
    assert cat["catalog_version"] != legacy["catalog_version"]  # fidelity is versioned


def test_fidelity_live_entry_without_ambiguity_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    f = dataclasses.replace(LIVE_ENTRY_ENGINE, ambiguity_mode=False)
    _pin(monkeypatch, f)
    assert f.ambiguity_modes == ()
    assert any("no ambiguity_mode" in g["description"]
               for g in build_catalog()["fidelity"]["gaps"])
    assert LIVE_ENTRY_ENGINE.ambiguity_modes == ("conservative", "optimistic")


def test_fidelity_matched_only_without_gaps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ec, "fidelity_gaps", lambda features=None: [])
    assert build_catalog()["fidelity"] == {"status": "matched", "gaps": []}


def test_dead_zone_dropped_when_production_path_ignores_it(
        monkeypatch: pytest.MonkeyPatch) -> None:
    _pin(monkeypatch, LIVE_ENTRY_ENGINE)
    assert "dead_zone" not in [p["name"] for p in build_catalog()["params"]]
    _, errs = validate_overrides({"dead_zone": ["10:00", "10:30"]})
    assert errs == ["dead_zone: not modelled by this engine's production entry path"]
    assert validate_overrides({"rvol_min": 2.0})[1] == []


def _write_engine(root: Path, *, live: bool, modes: bool, dead_zone: bool) -> Path:
    (root / "engine.py").write_text(
        "def _run_day_production(params, ctx):\n"
        "    x = simulate_entries(ctx)\n"
        + ("    m = params.ambiguity_mode\n" if modes else "")
        + ("    z = params.dead_zone\n" if dead_zone else "")
        if live else
        "def run_backtest(params):\n    return try_stop_entry(dead_zone=params.dead_zone)\n")
    if live:
        (root / "live_entry.py").write_text(
            ("AMBIGUITY_MODES = ('conservative', 'optimistic')\n" if modes else "")
            + "def simulate_entries(ctx):\n    return None\n")
        (root / "macro_calendar.py").write_text("def macro_blackout_event(d):\n    return None\n")
    return root


@pytest.mark.parametrize(("live", "modes", "dead_zone"), [
    (False, False, True), (True, True, False), (True, False, False), (True, True, True)])
def test_detect_engine_features_from_sources(tmp_path: Path, live: bool, modes: bool,
                                             dead_zone: bool) -> None:
    f = ec.detect_engine_features(_write_engine(tmp_path, live=live, modes=modes,
                                                dead_zone=dead_zone))
    assert f == ec.EngineFeatures(ambiguity_mode=live and modes, live_entry=live,
                                  dead_zone_modelled=dead_zone)


def test_detect_engine_features_on_this_tree() -> None:
    """The real engine: live-parity entry path with ambiguity_mode (alt-backend #54),
    fidelity brackets and regime playbooks."""
    fields = {f.name for f in dataclasses.fields(StrategyParams)}
    f = ec.detect_engine_features()
    assert f.ambiguity_mode == ("ambiguity_mode" in fields)
    if (REPO / "backtest" / "live_entry.py").exists():
        assert f == ec.PLAYBOOK_ENGINE
        assert dataclasses.replace(f, playbooks=False) == BRACKETED_ENGINE


def test_build_run_config_sets_ambiguity_mode() -> None:
    fields = {f.name for f in dataclasses.fields(StrategyParams)}
    if "ambiguity_mode" not in fields:
        with pytest.raises(ValueError, match="no ambiguity_mode"):
            build_run_config(None, date(2022, 1, 3), date(2022, 1, 7), "b", "optimistic")
        return
    cfg = build_run_config({"rvol_min": 2.0}, date(2022, 1, 3), date(2022, 1, 7), "v",
                           "optimistic")
    assert cfg.params.ambiguity_mode == "optimistic"  # type: ignore[attr-defined]
    assert cfg.params.rvol_min == Decimal("2.0")
    with pytest.raises(ValueError, match="not in"):
        build_run_config(None, date(2022, 1, 3), date(2022, 1, 7), "b", "median")


def test_breakeven_and_timing_promotion_edit_rule_manifest() -> None:
    files = {"app/research/alt_orb.py": (REPO / "app/research/alt_orb.py").read_text()}
    edits = plan_edits({"breakeven_at_r": "1.0", "eod_exit_min_before_close": 10,
                        "entry_cutoff_min_before_close": 45}, _reader(files))
    ao = edits["app/research/alt_orb.py"]
    assert '"breakeven_at_r": (\n        Decimal("1.0"),' in ao
    assert '"eod_liquidation_min_before_close": (10,' in ao
    assert '"entry_cutoff_min_before_close": (45,' in ao
    assert set(edits) == {"app/research/alt_orb.py"}
    assert "1.0" in SPECS_BY_NAME["breakeven_at_r"].choices  # type: ignore[operator]


def test_dead_zone_testable_but_not_promotable() -> None:
    _, errs = validate_overrides({"dead_zone": ["10:00", "10:30"]})
    assert errs == []
    assert PROMOTION_MAP["dead_zone"].unmapped_reason


R_UNIT_EXCLUDED = ("stop_mode", "risk_per_trade", "max_symbol_notional_pct",
                   "liquidity_cap_pct", "min_quantity")


def test_catalog_param_list_is_r_unit_only() -> None:
    """v1.3: params whose effect is not measured in R units are not in the catalog."""
    assert [s.name for s in PARAM_SPECS] == [
        "rvol_min", "top_n", "min_open_price", "dead_zone",
        "entry_cutoff_min_before_close", "eod_exit_min_before_close",
        "profit_target_r", "breakeven_at_r"]
    for name in R_UNIT_EXCLUDED:
        assert name not in SPECS_BY_NAME and name not in PROMOTION_MAP
        assert any(name in n and "not evaluated in R units" in n
                   for n in not_backtestable())


def test_time_range_publishes_bounds_and_validates_from_them() -> None:
    dz = next(p for p in build_catalog()["params"] if p["name"] == "dead_zone")
    assert (dz["min"], dz["max"], dz["max_minutes"]) == ("09:35", "15:55", 120)
    assert validate_overrides({"dead_zone": ["09:35", "11:35"]})[1] == []
    assert validate_overrides({"dead_zone": ["14:00", "15:55"]})[1] == []
    assert "at most 120" in validate_overrides({"dead_zone": ["09:35", "11:36"]})[1][0]
    assert "15:55" in validate_overrides({"dead_zone": ["15:00", "15:56"]})[1][0]
    assert "09:35" in validate_overrides({"dead_zone": ["09:34", "10:00"]})[1][0]


# ---------------------------------------------------------------------------
# Contract v1.6: bracket corners + per-parameter fidelity
# ---------------------------------------------------------------------------

PESS = "amb=conservative|fill=through|exit=stop_first|agi=max_haircut"
OPT = "amb=optimistic|fill=touch|exit=target_first|agi=off"
PESS_TF = "amb=conservative|fill=through|exit=target_first|agi=max_haircut"


def test_corner_set_v16_exact() -> None:
    f = BRACKETED_ENGINE
    for ov in ({"rvol_min": 2.0}, {"top_n": 10}, {"min_open_price": 10.0},
               {"entry_cutoff_min_before_close": 60}):
        assert [c.name for c in ec.corner_set(ov, f)] == [PESS, OPT]
    for ov in ({"profit_target_r": "2.0"}, {"breakeven_at_r": "1.0"},
               {"eod_exit_min_before_close": 20}, {"rvol_min": 2.0, "breakeven_at_r": "1.0"}):
        assert [c.name for c in ec.corner_set(ov, f)] == [PESS, OPT, PESS_TF]
    c = ec.corner_set({"breakeven_at_r": "1.0"}, f)[2]
    assert dict(c.settings) == {"ambiguity_mode": "conservative", "fill_mode": "through",
                                "exit_order": "target_first", "agi_sizing": "max_haircut"}
    # older engines: v1.5 modes / nothing
    assert [c.name for c in ec.corner_set({"top_n": 10}, LIVE_ENTRY_ENGINE)] == [
        "conservative", "optimistic"]
    assert ec.corner_set({"top_n": 10}, LEGACY_ENGINE) == ()


def test_build_run_config_applies_corner() -> None:
    c = ec.corner_set({"breakeven_at_r": "1.0"}, BRACKETED_ENGINE)[1]
    cfg = build_run_config({"breakeven_at_r": "1.0"}, date(2022, 1, 3), date(2022, 1, 7),
                           "v", corner=c)
    p = cfg.params
    assert (p.ambiguity_mode, p.fill_mode, p.exit_order, p.agi_sizing) == (
        "optimistic", "touch", "target_first", "off")
    assert p.breakeven_at_r == Decimal("1.0")
    with pytest.raises(ValueError, match="invalid fill_mode"):
        build_run_config(None, date(2022, 1, 3), date(2022, 1, 7), "b",
                         corner=ec.Corner("x", (("fill_mode", "queue"),)))


def test_fidelity_bracketed_engine_per_parameter(monkeypatch: pytest.MonkeyPatch) -> None:
    """v1.6 engine + runner sizing at the pinned live equity: only the universe gap is
    left and it blocks exactly the selection params."""
    _pin(monkeypatch, BRACKETED_ENGINE)
    cat = build_catalog()
    fid = cat["fidelity"]
    assert fid["status"] == "partial"
    assert [g["id"] for g in fid["gaps"]] == ["universe_selection", "research_only"]
    assert fid["gaps"][0]["affects"] == ["rvol_min", "top_n", "min_open_price"]
    assert fid["gaps"][1]["affects"] == ["rvol_min", "profit_target_r"]
    assert "no take-profit leg" in fid["gaps"][1]["description"]
    text = " ".join(g["description"] for g in fid["gaps"])
    for gone in ("queue position", "09:35:30", "exit intra-bar", "alt-agi sizing",
                 "account scale"):
        assert gone not in text, gone
    assert all(len(g["description"]) <= 1000 for g in fid["gaps"])
    nb = " ".join(cat["not_backtestable"])
    assert PESS in nb and OPT in nb and PESS_TF in nb
    assert "daily_loss_limit_usd: modelled like live" in nb
    assert "account scale: every arm is sized at the live paper account equity" in nb
    assert "no flatten model" not in nb
    # alt-agi ExperimentCatalog.required_corners: list[str], 2..16 unique names
    assert cat["required_corners"] == [PESS, OPT]


def test_exit_and_timing_params_are_fidelity_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pins the v1.6 result: with sizing at the pinned live equity no unbracketed gap
    affects the exit / timing params that have a live promotion target; the universe gap
    blocks the selection params and research_only every PROMOTION_MAP-unmapped param."""
    _pin(monkeypatch, BRACKETED_ENGINE)
    ok = {p["name"]: p["fidelity_ok"] for p in build_catalog()["params"]}
    assert ok == {"rvol_min": False, "top_n": False, "min_open_price": False,
                  "entry_cutoff_min_before_close": True, "eod_exit_min_before_close": True,
                  "profit_target_r": False, "breakeven_at_r": True}
    for name, flag in ok.items():  # never fidelity_ok without a live promotion target
        assert not (flag and PROMOTION_MAP[name].unmapped_reason), name


def _alt_agi_schema() -> dict:
    import json  # noqa: PLC0415
    return json.loads((Path(__file__).parent / "fixtures"
                       / "alt_agi_experiment_catalog.schema.json").read_text())


@pytest.mark.parametrize("engine", ["legacy", "live_entry", "bracketed"])
def test_catalog_validates_against_alt_agi_contract(monkeypatch: pytest.MonkeyPatch,
                                                    engine: str) -> None:
    """build_catalog() must pass alt-agi's ExperimentCatalog (PUT /v1/experiments/catalog,
    extra=forbid): the vendored JSON schema (source sha in its $comment) plus the model
    validators the schema cannot express."""
    import jsonschema  # noqa: PLC0415
    _pin(monkeypatch, {"legacy": LEGACY_ENGINE, "live_entry": LIVE_ENTRY_ENGINE,
                       "bracketed": BRACKETED_ENGINE}[engine])
    schema = _alt_agi_schema()
    assert "e90f57852ffc316c71de32c174f179d49448d628" in schema["$comment"]
    cat = build_catalog("a" * 40)
    jsonschema.validate(cat, schema)
    # model validators (alt_agi/contracts/experiments.py)
    fid = cat["fidelity"]
    assert fid["status"] in ("matched", "partial")
    assert not (fid["status"] == "partial" and not fid["gaps"])
    assert len({g["id"] for g in fid["gaps"]}) == len(fid["gaps"])
    all_gap = any(g["affects"] == "all" for g in fid["gaps"])
    named = {n for g in fid["gaps"] if isinstance(g["affects"], list) for n in g["affects"]}
    for p in cat["params"]:
        assert not (p.get("fidelity_ok") and (all_gap or p["name"] in named)), p["name"]
    rc = cat.get("required_corners")
    if rc is not None:
        assert 2 <= len(rc) <= 16 and len(set(rc)) == len(rc)
    # a dict-shaped required_corners (the pre-fix shape) is rejected by the contract
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**cat, "required_corners": {"always": [PESS, OPT]}}, schema)


def test_required_corners_absent_without_brackets(monkeypatch: pytest.MonkeyPatch) -> None:
    _pin(monkeypatch, LIVE_ENTRY_ENGINE)
    assert "required_corners" not in build_catalog()


def test_detection_warns_when_live_entry_exists_but_is_not_detected(
        tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    root = _write_engine(tmp_path, live=True, modes=True, dead_zone=False)
    (root / "live_entry.py").write_text("def simulate_entries_renamed(ctx):\n    return None\n")
    with caplog.at_level("WARNING", logger="backtest.experiment_catalog"):
        f = ec.detect_engine_features(root)
    assert not f.live_entry
    assert any("not detected" in r.getMessage() and "live_entry" in r.getMessage()
               for r in caplog.records)


def test_detect_bracketed_engine_needs_engine_support(tmp_path: Path) -> None:
    root = _write_engine(tmp_path, live=True, modes=True, dead_zone=False)
    assert ec.detect_engine_features(root).fidelity_brackets is False
    (root / "engine.py").write_text(
        (root / "engine.py").read_text()
        + "    a, b, c, e = params.fill_mode, params.exit_order, params.agi_sizing, "
          "params.daily_loss_limit_usd\n")
    (root / "fills.py").write_text("FILL_MODES = ('touch', 'through')\n"
                                   "EXIT_ORDERS = ('stop_first', 'target_first')\n")
    assert ec.detect_engine_features(root) == BRACKETED_ENGINE
