"""Experiment parameter catalog — what an agent-proposed experiment may change.

The catalog is the allowlist the alt-agi experiment loop validates proposals against
(contract: /v1/experiments/catalog). Every entry is a ``StrategyParams`` field that the
backtest engine (backtest/engine.py) genuinely models AND that the cached data
(backtest_data/, 2016-01-04 → 2023-02-28) can support over its whole range. Everything
else production does is listed by ``not_backtestable()`` with the reason. Both the
parameter list and the ``fidelity`` block are derived from what this tree's engine models
(``engine_features()``: legacy stop entries vs the live-parity entry path).

Data-coverage bounds (why some bounds are one-sided at the production value):
  * minute bars are cached only for the RVOL ≥ 1.0 top-40 symbols per day (both
    directions) + SPY/QQQ (backtest/download.py CANDIDATE_TOP_N). ``rvol_min`` below 1.0
    or ``top_n`` above 20 would select symbols without minute bars, which the engine
    silently records as NO_TRIGGER — so rvol_min ≥ 1.0 and top_n ≤ 20.
  * the prefilter (ATR14 / ADV14 / price) is computed once at download time with fixed
    floors, so ``min_open_price`` can only be raised above the published $5 floor.

``current`` values come from ``backtest.config.production()`` (which itself reads
app.research.alt_orb.RULE_MANIFEST / app.research.orb_portfolio), never retyped here.

``PROMOTION_MAP`` says where each parameter's production value lives (file + symbol +
regex with one ``value`` group), used by ``experiments-promote`` to generate a minimal
textual edit at PR time. Parameters whose live behaviour is hard-coded order-path logic
(not a constant) are marked unmapped with the reason; promotion then fails safe.
"""

# Package layout (split from the former single module; every name stays importable here):
#   specs      ParamSpec, PARAM_SPECS, value conversion and per-value checks
#   features   engine feature detection, active_specs, fidelity bracket corners
#   promotion  PROMOTION_MAP and promotion / revert edits
#   fidelity   not_backtestable, fidelity gaps
#   playbooks  regime playbooks: catalog block, validation, playbook promotion edits
#   catalog    build_catalog, override validation, build_run_config

from __future__ import annotations

from backtest.config import RunConfig, StrategyParams, production
from backtest.experiment_catalog.catalog import (
    build_catalog,
    build_run_config,
    catalog_version,
    current_values,
    forward_arm_overrides,
    validate_overrides,
)
from backtest.experiment_catalog.features import (
    _BACKTEST_DIR,
    _DIM_VALUES,
    AGI_SIZINGS,
    AMBIGUITY_MODES,
    BRACKET_DIMS,
    BRACKETED_ENGINE,
    EXIT_ORDERS,
    EXIT_PARAMS,
    FILL_MODES,
    LEGACY_ENGINE,
    LIVE_ENTRY_ENGINE,
    OPTIMISTIC_CORNER,
    PESSIMISTIC_CORNER,
    PLAYBOOK_ENGINE,
    Corner,
    EngineFeatures,
    _cached_features,
    _corner,
    _function,
    _literal_tuple,
    _parse,
    _reads_name,
    active_specs,
    corner_set,
    detect_engine_features,
    engine_features,
    logger,
    required_corners,
)
from backtest.experiment_catalog.fidelity import (
    _GAP_NO_AMBIGUITY,
    _GAPS_BRACKETED,
    _GAPS_COMMON,
    _GAPS_LEGACY,
    _GAPS_LIVE_ENTRY,
    _NB_AMBIGUITY,
    _NB_BRACKETS,
    _NB_COMMON,
    _NB_LEGACY,
    _NB_LIVE_ENTRY,
    _NB_LIVE_ENTRY_BRACKETED,
    _NB_NO_DEAD_ZONE,
    _legacy_gap_dicts,
    _promoted_playbook_gap,
    _research_only_gap,
    fidelity,
    fidelity_gaps,
    not_backtestable,
    param_fidelity_ok,
)
from backtest.experiment_catalog.playbooks import (
    _PLAYBOOK_LINE,
    PLAYBOOK_FILE,
    PLAYBOOK_LIVE_RULES,
    PLAYBOOK_MAX_SET,
    PLAYBOOK_PARAMS,
    _read_playbooks,
    _render_playbooks,
    _write_playbooks,
    plan_playbook_edits,
    plan_playbook_revert,
    playbook_block,
    playbook_live_values,
    playbook_params,
    validate_playbook,
)
from backtest.experiment_catalog.promotion import (
    _AO,
    PROMOTION_MAP,
    Location,
    Promotion,
    PromotionError,
    _coerce,
    _rm,
    plan_edits,
    plan_revert_edits,
    render_value,
)
from backtest.experiment_catalog.specs import (
    _BE_CHOICES,
    _HHMM,
    _PT_CHOICES,
    BASE_PRESET,
    CATALOG_SCHEMA,
    DATA_WINDOW,
    ENGINE,
    MAX_DEAD_ZONE_MINUTES,
    MAX_OVERRIDES,
    MIN_OVERRIDES,
    PARAM_SPECS,
    SPECS_BY_NAME,
    ParamSpec,
    _check_value,
    _dec_choices,
    _equal,
    _json_value,
    _minutes,
    _params_value,
)

__all__ = [
    "RunConfig",
    "StrategyParams",
    "production",
    "BASE_PRESET",
    "CATALOG_SCHEMA",
    "DATA_WINDOW",
    "ENGINE",
    "MAX_DEAD_ZONE_MINUTES",
    "MAX_OVERRIDES",
    "MIN_OVERRIDES",
    "PARAM_SPECS",
    "ParamSpec",
    "SPECS_BY_NAME",
    "_BE_CHOICES",
    "_HHMM",
    "_PT_CHOICES",
    "_check_value",
    "_dec_choices",
    "_equal",
    "_json_value",
    "_minutes",
    "_params_value",
    "AGI_SIZINGS",
    "AMBIGUITY_MODES",
    "BRACKETED_ENGINE",
    "BRACKET_DIMS",
    "Corner",
    "EXIT_ORDERS",
    "EXIT_PARAMS",
    "EngineFeatures",
    "FILL_MODES",
    "LEGACY_ENGINE",
    "LIVE_ENTRY_ENGINE",
    "OPTIMISTIC_CORNER",
    "PESSIMISTIC_CORNER",
    "PLAYBOOK_ENGINE",
    "_BACKTEST_DIR",
    "_DIM_VALUES",
    "_cached_features",
    "_corner",
    "_function",
    "_literal_tuple",
    "_parse",
    "_reads_name",
    "active_specs",
    "corner_set",
    "detect_engine_features",
    "engine_features",
    "logger",
    "required_corners",
    "Location",
    "PROMOTION_MAP",
    "Promotion",
    "PromotionError",
    "_AO",
    "_coerce",
    "_rm",
    "plan_edits",
    "plan_revert_edits",
    "render_value",
    "_GAPS_BRACKETED",
    "_GAPS_COMMON",
    "_GAPS_LEGACY",
    "_GAPS_LIVE_ENTRY",
    "_GAP_NO_AMBIGUITY",
    "_NB_AMBIGUITY",
    "_NB_BRACKETS",
    "_NB_COMMON",
    "_NB_LEGACY",
    "_NB_LIVE_ENTRY",
    "_NB_LIVE_ENTRY_BRACKETED",
    "_NB_NO_DEAD_ZONE",
    "_legacy_gap_dicts",
    "_promoted_playbook_gap",
    "_research_only_gap",
    "fidelity",
    "fidelity_gaps",
    "not_backtestable",
    "param_fidelity_ok",
    "PLAYBOOK_FILE",
    "PLAYBOOK_LIVE_RULES",
    "PLAYBOOK_MAX_SET",
    "PLAYBOOK_PARAMS",
    "_PLAYBOOK_LINE",
    "_read_playbooks",
    "_render_playbooks",
    "_write_playbooks",
    "plan_playbook_edits",
    "plan_playbook_revert",
    "playbook_block",
    "playbook_live_values",
    "playbook_params",
    "validate_playbook",
    "build_catalog",
    "build_run_config",
    "catalog_version",
    "current_values",
    "forward_arm_overrides",
    "validate_overrides",
]
