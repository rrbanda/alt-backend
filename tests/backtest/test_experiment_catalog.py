"""Experiment catalog: validity, stability, override validation, promotion mapping."""
from __future__ import annotations

import dataclasses
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from backtest.config import StrategyParams, production
from backtest.experiment_catalog import (
    FIDELITY_GAPS,
    NOT_BACKTESTABLE,
    PARAM_SPECS,
    PROMOTION_MAP,
    SPECS_BY_NAME,
    PromotionError,
    build_catalog,
    build_run_config,
    catalog_version,
    current_values,
    plan_edits,
    validate_overrides,
)

REPO = Path(__file__).resolve().parents[2]
TYPES = {"float", "int", "bool", "enum", "time_range|null"}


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
    assert cat["not_backtestable"] == list(NOT_BACKTESTABLE)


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
    diff = [a for a, b in zip(ao.splitlines(), FIXTURE_ALT_ORB.splitlines()) if a != b]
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


def test_fidelity_block_from_single_source(monkeypatch: pytest.MonkeyPatch) -> None:
    import backtest.experiment_catalog as ec
    cat = build_catalog()
    assert cat["fidelity"] == {"status": "partial", "gaps": list(FIDELITY_GAPS)}
    assert len(FIDELITY_GAPS) == 6
    for kw in ("retest", "rs_filter", "2026-2027", "sma200", "entry_limit", "ETF"):
        assert any(kw in g for g in FIDELITY_GAPS), kw
    monkeypatch.setattr(ec, "FIDELITY_GAPS", ())
    matched = ec.build_catalog()
    assert matched["fidelity"] == {"status": "matched", "gaps": []}
    assert matched["catalog_version"] != cat["catalog_version"]  # fidelity is versioned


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
        assert any(name in n and "not evaluated in R units" in n for n in NOT_BACKTESTABLE)


def test_time_range_publishes_bounds_and_validates_from_them() -> None:
    dz = next(p for p in build_catalog()["params"] if p["name"] == "dead_zone")
    assert (dz["min"], dz["max"], dz["max_minutes"]) == ("09:35", "15:55", 120)
    assert validate_overrides({"dead_zone": ["09:35", "11:35"]})[1] == []
    assert validate_overrides({"dead_zone": ["14:00", "15:55"]})[1] == []
    assert "at most 120" in validate_overrides({"dead_zone": ["09:35", "11:36"]})[1][0]
    assert "15:55" in validate_overrides({"dead_zone": ["15:00", "15:56"]})[1][0]
    assert "09:35" in validate_overrides({"dead_zone": ["09:34", "10:00"]})[1][0]
