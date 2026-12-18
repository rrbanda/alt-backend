"""Regime playbooks: catalog block, validation and playbook promotion edits."""

from __future__ import annotations

import ast
import re
from decimal import Decimal
from typing import Any

# Patchable names (engine_features, fidelity_gaps, current_values) are looked up on the
# package at call time, so monkeypatching backtest.experiment_catalog.<name> still
# reaches every caller (as it did when the catalog was a single module).
from backtest import experiment_catalog as _pkg
from backtest.config import RunConfig
from backtest.experiment_catalog.features import EngineFeatures, active_specs
from backtest.experiment_catalog.fidelity import fidelity, param_fidelity_ok
from backtest.experiment_catalog.promotion import PromotionError
from backtest.experiment_catalog.specs import SPECS_BY_NAME, _check_value, _equal, _params_value

# ---------------------------------------------------------------------------
# Regime playbooks (variant.playbook = {"when": <condition>, "set": {param: value}})
# ---------------------------------------------------------------------------
#
# A playbook changes 1-3 parameters only on sessions where a regime condition holds. The
# runner measures both arms on those sessions only. Only parameters that are fidelity_ok
# AND that the live worker can switch per session (app/research/alt_orb.py
# PLAYBOOK_RULES via session_rules -> ORBSessionState.rules) are allowed, so a passing playbook can
# become an automatic PR.

PLAYBOOK_PARAMS: tuple[str, ...] = (
    "entry_cutoff_min_before_close", "eod_exit_min_before_close", "breakeven_at_r",
)
PLAYBOOK_MAX_SET = 3
# catalog parameter → live RULE_MANIFEST rule name
PLAYBOOK_LIVE_RULES: dict[str, str] = {
    "entry_cutoff_min_before_close": "entry_cutoff_min_before_close",
    "eod_exit_min_before_close": "eod_liquidation_min_before_close",
    "breakeven_at_r": "breakeven_at_r",
}


def playbook_params(fid: dict[str, Any] | None = None,
                    features: EngineFeatures | None = None) -> list[str]:
    f = features or _pkg.engine_features()
    if not f.playbooks:
        return []
    fid = fid if fid is not None else fidelity(f)
    names = {s.name for s in active_specs(f)}
    return [p for p in PLAYBOOK_PARAMS if p in names and param_fidelity_ok(p, fid)]


def playbook_block(fid: dict[str, Any] | None = None,
                   features: EngineFeatures | None = None) -> dict[str, Any] | None:
    """The catalog's ``playbook`` block, or None on an engine without playbooks."""
    from backtest.regime import CONDITION_DESCRIPTIONS, CONDITIONS  # noqa: PLC0415

    f = features or _pkg.engine_features()
    params = playbook_params(fid, f)
    if not f.playbooks or not params:
        return None
    return {
        "conditions": [{"name": c, "description": CONDITION_DESCRIPTIONS[c]} for c in CONDITIONS],
        "params": params,
        "max_set": PLAYBOOK_MAX_SET,
        "measured_on": "regime sessions only: both arms' metric blocks (full / in_sample / "
                       "out_of_sample and daily) cover only the sessions where the condition "
                       "held",
        "overrides": "a playbook variant has empty overrides",
    }


def validate_playbook(
    playbook: Any, base: RunConfig | None = None,
) -> tuple[str | None, dict[str, Any], list[str]]:
    """Validate ``{"when", "set"}``. Returns (condition, StrategyParams-ready values,
    errors). Non-empty errors → do not run."""
    from backtest.regime import CONDITIONS  # noqa: PLC0415

    if not isinstance(playbook, dict) or set(playbook) != {"when", "set"}:
        return None, {}, ['playbook must be {"when": <condition>, "set": {param: value}}']
    errors: list[str] = []
    when, values = playbook.get("when"), playbook.get("set")
    if when not in CONDITIONS:
        errors.append(f"playbook.when must be one of {list(CONDITIONS)}")
    allowed = playbook_params()
    if not allowed:
        errors.append("this engine does not support regime playbooks")
    if not isinstance(values, dict) or not 1 <= len(values) <= PLAYBOOK_MAX_SET:
        return None, {}, errors + [f"playbook.set needs 1-{PLAYBOOK_MAX_SET} parameters"]
    cur = _pkg.current_values(base)
    out: dict[str, Any] = {}
    for name, v in values.items():
        spec = SPECS_BY_NAME.get(name)
        if spec is None or name not in allowed:
            errors.append(f"playbook.set.{name}: not a playbook parameter {allowed}")
            continue
        err = _check_value(spec, v)
        if err:
            errors.append(f"playbook.set.{name}: {err}")
            continue
        if _equal(spec, v, cur[name]):
            errors.append(f"playbook.set.{name}: equals the current production value")
            continue
        out[name] = _params_value(spec, v)
    if not errors:
        cut = values.get("entry_cutoff_min_before_close", cur.get("entry_cutoff_min_before_close"))
        eod = values.get("eod_exit_min_before_close", cur.get("eod_exit_min_before_close"))
        if isinstance(cut, int) and isinstance(eod, int) and cut < eod:
            errors.append("playbook: entry cutoff must not be later than the EOD exit")
    return (str(when) if not errors else None), (out if not errors else {}), errors


# -- regime playbook promotion (app/research/alt_orb.py RULE_MANIFEST["regime_playbooks"]) --

PLAYBOOK_FILE = "app/research/alt_orb.py"
_PLAYBOOK_LINE = re.compile(
    r'^(?P<prefix>[ \t]*"regime_playbooks":[ \t]*\()(?P<value>\{.*\})'
    r'(?P<suffix>,[ \t]*ALT_ADAPTATION\),)(?P<tail>[ \t]*#[^\n]*)?[ \t]*$', re.M)


def playbook_live_values(playbook_set: dict[str, Any]) -> dict[str, Any]:
    """Catalog values → live RULE_MANIFEST playbook values (minutes as int; breakeven as a
    decimal string or None)."""
    out: dict[str, Any] = {}
    for name, v in playbook_set.items():
        rule = PLAYBOOK_LIVE_RULES.get(name)
        if rule is None:
            raise PromotionError(f"playbook parameter {name} has no live rule")
        if name == "breakeven_at_r":
            out[rule] = None if v == "none" else str(Decimal(str(v)))
        else:
            out[rule] = int(v)
    return out


def _render_playbooks(books: dict[str, dict[str, Any]]) -> str:
    def _v(x: Any) -> str:
        return "None" if x is None else (f'"{x}"' if isinstance(x, str) else str(int(x)))
    inner = ", ".join(
        f'"{cond}": {{' + ", ".join(f'"{k}": {_v(v)}' for k, v in sorted(book.items())) + "}"
        for cond, book in sorted(books.items()))
    return "{" + inner + "}"


def _read_playbooks(text: str) -> tuple[re.Match[str], dict[str, dict[str, Any]]]:
    matches = list(_PLAYBOOK_LINE.finditer(text))
    if len(matches) != 1:
        raise PromotionError(f"{PLAYBOOK_FILE}: regime_playbooks line matched {len(matches)} "
                             "times (expected exactly 1, on one line) — mapping out of date")
    m = matches[0]
    try:
        books = ast.literal_eval(m.group("value"))
    except (ValueError, SyntaxError) as exc:
        raise PromotionError(f"{PLAYBOOK_FILE}: regime_playbooks is not a literal: {exc}") from exc
    if not isinstance(books, dict):
        raise PromotionError(f"{PLAYBOOK_FILE}: regime_playbooks is not a dict")
    return m, books


def _write_playbooks(text: str, m: re.Match[str], books: dict[str, dict[str, Any]]) -> str:
    s, e = m.span("value")
    new = text[:s] + _render_playbooks(books) + text[e:]
    try:
        compile(new, PLAYBOOK_FILE, "exec")
    except SyntaxError as exc:  # pragma: no cover — defensive
        raise PromotionError(f"playbook edit does not compile: {exc}") from exc
    return new


def plan_playbook_edits(playbook: dict[str, Any], read_file: Any) -> dict[str, str]:
    """{path: new text} adding ``playbook`` to RULE_MANIFEST["regime_playbooks"]. Refuses
    when the condition already has a (different or identical) playbook in production."""
    from backtest.regime import CONDITIONS  # noqa: PLC0415

    when, values = playbook.get("when"), playbook.get("set")
    if when not in CONDITIONS or not isinstance(values, dict) or not values:
        raise PromotionError("playbook must be {when: <condition>, set: {...}}")
    for name, v in values.items():
        spec = SPECS_BY_NAME.get(name)
        if spec is None or name not in PLAYBOOK_PARAMS:
            raise PromotionError(f"{name}: not a playbook parameter")
        err = _check_value(spec, v)
        if err:
            raise PromotionError(f"playbook.set.{name}: {err}")
    try:
        text = read_file(PLAYBOOK_FILE)
    except OSError as exc:
        raise PromotionError(f"cannot read {PLAYBOOK_FILE}: {exc}") from exc
    m, books = _read_playbooks(text)
    if when in books:
        raise PromotionError(f"production already has a {when} playbook {books[when]!r} — "
                             "a second one needs a human decision")
    live = playbook_live_values(values)
    from app.research.alt_orb import validate_playbook_values  # noqa: PLC0415
    bad = validate_playbook_values(live)
    if bad:
        raise PromotionError("playbook fails the live validator: " + "; ".join(bad))
    return {PLAYBOOK_FILE: _write_playbooks(text, m, {**books, str(when): live})}


def plan_playbook_revert(playbook: dict[str, Any], read_file: Any) -> dict[str, str]:
    """{path: new text} removing a promoted playbook. Production must still hold exactly
    the promoted values for that condition."""
    when, values = playbook.get("when"), playbook.get("set")
    if not isinstance(values, dict):
        raise PromotionError("playbook must be {when, set}")
    try:
        text = read_file(PLAYBOOK_FILE)
    except OSError as exc:
        raise PromotionError(f"cannot read {PLAYBOOK_FILE}: {exc}") from exc
    m, books = _read_playbooks(text)
    if books.get(str(when)) != playbook_live_values(values):
        raise PromotionError(f"production {when} playbook is {books.get(str(when))!r}, not the "
                             "promoted values — revert by hand")
    rest = {k: v for k, v in books.items() if k != when}
    return {PLAYBOOK_FILE: _write_playbooks(text, m, rest)}
