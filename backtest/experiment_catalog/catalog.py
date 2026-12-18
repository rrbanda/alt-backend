"""The catalog document, override validation and the override -> RunConfig mapping."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from datetime import date
from decimal import Decimal
from typing import Any

from backtest.config import RunConfig, production
from backtest.experiment_catalog.features import (
    _DIM_VALUES,
    AMBIGUITY_MODES,
    Corner,
    active_specs,
    required_corners,
)
from backtest.experiment_catalog.fidelity import fidelity, not_backtestable, param_fidelity_ok
from backtest.experiment_catalog.playbooks import playbook_block, validate_playbook
from backtest.experiment_catalog.specs import (
    BASE_PRESET,
    DATA_WINDOW,
    ENGINE,
    MAX_OVERRIDES,
    MIN_OVERRIDES,
    SPECS_BY_NAME,
    _check_value,
    _equal,
    _json_value,
    _params_value,
)


def current_values(base: RunConfig | None = None) -> dict[str, Any]:
    params = (base or production()).params
    return {s.name: _json_value(s, getattr(params, s.name)) for s in active_specs()}


def build_catalog(engine_ref: str = "unknown", base: RunConfig | None = None) -> dict[str, Any]:
    """The catalog document published to PUT /v1/experiments/catalog."""
    cur = current_values(base)
    fid = fidelity()
    params: list[dict[str, Any]] = []
    for s in active_specs():
        entry: dict[str, Any] = {
            "name": s.name, "type": s.type, "current": cur[s.name],
            "description": s.description, "fidelity_ok": param_fidelity_ok(s.name, fid),
        }
        if s.min is not None:
            entry["min"] = s.min
        if s.max is not None:
            entry["max"] = s.max
        if s.max_minutes is not None:
            entry["max_minutes"] = s.max_minutes
        if s.choices is not None:
            entry["choices"] = list(s.choices)
        params.append(entry)
    doc: dict[str, Any] = {
        "engine": ENGINE,
        "base_preset": BASE_PRESET,
        "data_window": dict(DATA_WINDOW),
        "params": params,
        "not_backtestable": list(not_backtestable()),
        "fidelity": fid,
    }
    rc = required_corners()
    if rc is not None:
        doc["required_corners"] = rc
    pb = playbook_block(fid=fid)
    if pb is not None:
        doc["playbook"] = pb
    doc["catalog_version"] = catalog_version(doc)
    doc["engine_ref"] = engine_ref
    return doc


def catalog_version(doc: dict[str, Any]) -> str:
    """sha256 over the canonical catalog content (engine_ref excluded, so the version
    only changes when parameters, bounds, current values or caveats change)."""
    canon = {k: doc[k] for k in ("engine", "base_preset", "data_window", "params",
                                 "not_backtestable", "fidelity", "required_corners",
                                 "playbook")
             if k in doc}
    blob = json.dumps(canon, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()


# ---------------------------------------------------------------------------
# Override validation (defense in depth — alt-agi validates first)
# ---------------------------------------------------------------------------


def validate_overrides(
    overrides: Any, base: RunConfig | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Validate overrides against the catalog.

    Returns (StrategyParams-ready values, errors). Non-empty errors → do not run.
    """
    errors: list[str] = []
    if not isinstance(overrides, dict):
        return {}, ["overrides must be an object"]
    if not MIN_OVERRIDES <= len(overrides) <= MAX_OVERRIDES:
        errors.append(f"need {MIN_OVERRIDES}-{MAX_OVERRIDES} overrides, got {len(overrides)}")
    cur = current_values(base)
    out: dict[str, Any] = {}
    for name, v in overrides.items():
        spec = SPECS_BY_NAME.get(name)
        if spec is None:
            errors.append(f"{name}: not in the catalog")
            continue
        if name not in cur:
            errors.append(f"{name}: not modelled by this engine's production entry path")
            continue
        err = _check_value(spec, v)
        if err:
            errors.append(f"{name}: {err}")
            continue
        if _equal(spec, v, cur[name]):
            errors.append(f"{name}: equals the current production value")
            continue
        out[name] = _params_value(spec, v)
    return (out if not errors else {}), errors



def forward_arm_overrides(
    old_values: Any, new_values: Any, base: RunConfig | None = None,
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """Contract v1.7 forward run: (baseline overrides, variant overrides, errors).

    After a promotion is merged the CURRENT production preset already holds the promoted
    (new) values, so each arm only overrides the parameters whose value differs from the
    current preset: the baseline restores the old values, the variant usually needs no
    override at all (but re-applies a new value if production drifted since the merge).
    Both value sets are checked against the catalog (type / bounds / choices). The two
    arms must differ in at least one parameter."""
    errors: list[str] = []
    if not isinstance(old_values, dict) or not isinstance(new_values, dict):
        return {}, {}, ["forward old/new values must be objects"]
    if not new_values or set(old_values) != set(new_values):
        return {}, {}, [f"forward old values {sorted(old_values)} must cover exactly the "
                        f"promoted parameters {sorted(new_values)}"]
    if len(new_values) > MAX_OVERRIDES:
        errors.append(f"need at most {MAX_OVERRIDES} promoted parameters, got {len(new_values)}")
    cur = current_values(base)
    base_ov: dict[str, Any] = {}
    var_ov: dict[str, Any] = {}
    differs = False
    for name in sorted(new_values):
        spec = SPECS_BY_NAME.get(name)
        if spec is None or name not in cur:
            errors.append(f"{name}: not in this engine's catalog")
            continue
        old, new = old_values[name], new_values[name]
        bad = [f"{name} {which} value: {err}" for which, err in
               (("old", _check_value(spec, old)), ("new", _check_value(spec, new))) if err]
        if bad:
            errors += bad
            continue
        differs = differs or not _equal(spec, old, new)
        if not _equal(spec, old, cur[name]):
            base_ov[name] = old
        if not _equal(spec, new, cur[name]):
            var_ov[name] = new
    if not errors and not differs:
        errors.append("forward old values equal the promoted values — nothing to compare")
    return (base_ov, var_ov, errors) if not errors else ({}, {}, errors)


def build_run_config(
    overrides: dict[str, Any] | None, start: date, end: date, name: str,
    ambiguity_mode: str | None = None, corner: Corner | None = None,
    account_equity: Decimal | None = None, playbook: dict[str, Any] | None = None,
) -> RunConfig:
    """production() over [start, end] with the validated overrides applied.

    ``overrides`` are raw (JSON) values; they are re-validated here so nothing reaches
    the engine without passing the catalog. ``None``/{} → the baseline.
    ``ambiguity_mode`` (contract v1.5) sets StrategyParams.ambiguity_mode; ``None`` keeps
    the preset (the only option on an engine without the field).
    """
    base = production(name=name, start=start, end=end)
    if ambiguity_mode is not None:
        if ambiguity_mode not in AMBIGUITY_MODES:
            raise ValueError(f"ambiguity_mode {ambiguity_mode!r} not in {AMBIGUITY_MODES}")
        if "ambiguity_mode" not in {f.name for f in dataclasses.fields(base.params)}:
            raise ValueError("this engine's StrategyParams has no ambiguity_mode")
        base = dataclasses.replace(
            base, params=dataclasses.replace(base.params, ambiguity_mode=ambiguity_mode))
    if account_equity is not None:
        # size at the pinned live account equity, every session (no compounding)
        if not (account_equity.is_finite() and account_equity > 0):
            raise ValueError(f"account_equity must be a positive number, got {account_equity}")
        base = dataclasses.replace(base, initial_equity=account_equity, compounding=False)
    if corner is not None:
        fields = {f.name for f in dataclasses.fields(base.params)}
        settings: dict[str, Any] = dict(corner.settings)
        for fld, val in settings.items():
            if fld not in _DIM_VALUES or val not in _DIM_VALUES[fld]:
                raise ValueError(f"corner {corner.name!r}: invalid {fld}={val!r}")
            if fld not in fields:
                raise ValueError(f"this engine's StrategyParams has no {fld}")
        base = dataclasses.replace(base, params=dataclasses.replace(base.params, **settings))
    if playbook:
        if overrides:
            raise ValueError("a playbook variant has empty overrides")
        when, pb_values, pb_errors = validate_playbook(playbook, base)
        if pb_errors:
            raise ValueError("invalid playbook: " + "; ".join(pb_errors))
        return dataclasses.replace(base, playbook_when=when,
                                   playbook_set=tuple(sorted(pb_values.items())))
    if not overrides:
        return base
    values, errors = validate_overrides(overrides, base)
    if errors:
        raise ValueError("invalid overrides: " + "; ".join(errors))
    return dataclasses.replace(base, params=dataclasses.replace(base.params, **values))

