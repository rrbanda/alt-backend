"""contracts/strategy-spec.schema.json: valid specs pass, relaxing or escaping specs fail."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from app.strategies.d2_balanced_trend import D2BalancedTrend
from backtest.strategy_sim import trial
from backtest.strategy_sim.conformance import check_test_vectors

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = json.loads((ROOT / "contracts" / "strategy-spec.schema.json").read_text())
VECTORS = json.loads((ROOT / "app" / "strategies" / "d2_balanced_trend" /
                      "test_vectors.json").read_text())["vectors"]
SPEC: dict[str, Any] = {
    "schema": "altoguarda.strategy-spec.v1", "strategy_id": "d2-example",
    "package": "d2_example", "version": "1.0.0",
    "hypothesis": "A 60/40 stock/bond mix with a 200-day trend filter per sleeve beats cash.",
    "cadence": "daily",
    "universe": {"kind": "instruments", "instruments": ["SPY", "IEF"]},
    "rules": {"review": "second-to-last session of each month",
              "signals": ["each sleeve's close vs its 200-day SMA"],
              "entries": ["hold a sleeve while above its SMA"],
              "exits": ["move a sleeve to cash below its SMA"], "sizing": "60% SPY, 40% IEF",
              "building_blocks": ["app.strategy_sdk.screens.above_sma"]},
    "pass_rule": {"template": "beat-cash-v1", "overrides": {"max_drawdown": -0.12}},
    "test_vectors": VECTORS, "source": {"idea_id": "idea-1"},
}


def _validator() -> jsonschema.Draft202012Validator:
    return jsonschema.Draft202012Validator(SCHEMA,
                                           format_checker=jsonschema.FormatChecker())


def test_schema_is_valid_and_accepts_a_spec() -> None:
    jsonschema.Draft202012Validator.check_schema(SCHEMA)
    _validator().validate(SPEC)


def test_spec_vectors_replay_through_the_conformance_kit() -> None:
    assert check_test_vectors(D2BalancedTrend, {"vectors": SPEC["test_vectors"]}).passed


@pytest.mark.parametrize("mutate", [
    lambda s: s["pass_rule"]["overrides"].update(max_drawdown=-0.30),
    lambda s: s["pass_rule"]["overrides"].update(min_deflated_sharpe=0.5),
    lambda s: s["pass_rule"]["overrides"].update(must_survive_stress=False),
    lambda s: s["pass_rule"].update(template="anything"),
    lambda s: s.update(cadence="intraday"),
    lambda s: s.update(package="registry"),
    lambda s: s.update(package="../evil"),
    lambda s: s.update(windows={"development": ["2020-01-01", "2021-01-01"]}),
    lambda s: s.update(test_vectors=s["test_vectors"][:1]),
    lambda s: s["universe"].update(instruments=[]),
])
def test_schema_rejects(mutate: Any) -> None:
    bad = copy.deepcopy(SPEC)
    mutate(bad)
    assert list(_validator().iter_errors(bad))


def test_schema_overrides_match_the_trial_runner() -> None:
    props = SCHEMA["properties"]["pass_rule"]["properties"]["overrides"]["properties"]
    template = trial.TEMPLATES["beat-cash-v1"]
    assert set(props) == set(trial._TIGHTER) | set(trial._BOOL_ONLY_ON)
    assert props["cagr_margin_vs_bil"]["minimum"] == template.cagr_margin_vs_bil
    assert props["max_drawdown"]["minimum"] == template.max_drawdown
    assert props["max_turnover"]["maximum"] == template.max_turnover
    assert props["min_deflated_sharpe"]["minimum"] == template.min_deflated_sharpe
    assert props["holdout_years_above_bil"]["minimum"] == template.holdout_years_above_bil
    assert SCHEMA["properties"]["pass_rule"]["properties"]["template"]["enum"] == \
        sorted(trial.TEMPLATES)
