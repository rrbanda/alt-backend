"""Promotion mapping (catalog param -> production location) and promotion / revert edits."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

# Patchable names (engine_features, fidelity_gaps, current_values) are looked up on the
# package at call time, so monkeypatching backtest.experiment_catalog.<name> still
# reaches every caller (as it did when the catalog was a single module).
from backtest import experiment_catalog as _pkg
from backtest.experiment_catalog.specs import SPECS_BY_NAME, ParamSpec, _check_value, _equal

# ---------------------------------------------------------------------------
# Promotion mapping: catalog param → where production defines it
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Location:
    file: str           # repo-relative path
    symbol: str         # human-readable symbol name
    pattern: str        # regex with exactly one (?P<value>...) group; must match once


@dataclass(frozen=True)
class Promotion:
    locations: tuple[Location, ...] = ()
    unmapped_reason: str | None = None


_AO = "app/research/alt_orb.py"


def _rm(key: str, decimal: bool, multiline_open: bool = False) -> Location:
    ws = r"\s*" if multiline_open else ""
    if decimal:
        pat = rf'"{key}":\s*\({ws}\s*Decimal\("(?P<value>[^"]+)"\)'
    else:
        pat = rf'"{key}":\s*\({ws}\s*(?P<value>\d+),'
    return Location(_AO, f'RULE_MANIFEST["{key}"]', pat)


PROMOTION_MAP: dict[str, Promotion] = {
    # RULE_MANIFEST["rvol_threshold"] also drives the live premarket TradingView RVOL
    # filter (orb_scan), orb_full_universe and the 09:35 freeze; the backtest models only
    # the last of these, so a passing result cannot be promoted by a constant edit.
    "rvol_min": Promotion(unmapped_reason=(
        "RULE_MANIFEST rvol_threshold is shared with the unmodelled premarket "
        "TradingView RVOL filter (app/orb_scan.py) and orb_full_universe; promoting "
        "needs a separate freeze-only threshold")),
    "top_n": Promotion((
        _rm("candidate_count", False),
        Location("app/orb_or_collection.py", "top20 = candidates_raw[:N]",
                 r"top20 = candidates_raw\[:(?P<value>\d+)\]"),
    )),
    "min_open_price": Promotion((_rm("universe_price_min", True),)),
    # live orb_eod reads these via alt_orb.BASE_RULES (sess.rules unless a playbook applies)
    "entry_cutoff_min_before_close": Promotion((_rm("entry_cutoff_min_before_close", False),)),
    "eod_exit_min_before_close": Promotion((_rm("eod_liquidation_min_before_close", False),)),
    # live orb_stops._check_and_move_breakeven reads RULE_MANIFEST["breakeven_at_r"]
    "breakeven_at_r": Promotion((Location(
        _AO, 'RULE_MANIFEST["breakeven_at_r"]',
        r'"breakeven_at_r":\s*\(\s*(?P<value>None|Decimal\("[^"]+"\)),'),)),
    "dead_zone": Promotion(unmapped_reason=(
        "no live code path reads a dead zone (removed from live 2026-12-01); promoting "
        "needs new entry-gate code")),
    "profit_target_r": Promotion(unmapped_reason=(
        "live exit_rule is stop_or_eod with no take-profit leg (orb_entry / "
        "execution.intents); a target needs order-path code")),
}
assert set(PROMOTION_MAP) == set(SPECS_BY_NAME)


def render_value(spec: ParamSpec, json_value: Any) -> str:
    """Textual form of a value at a promotion location (the regex group content)."""
    if spec.type == "int":
        return str(int(json_value))
    if spec.type == "float":
        return str(Decimal(str(json_value)))
    if spec.type == "enum" and spec.name == "breakeven_at_r":
        return "None" if json_value == "none" else f'Decimal("{json_value}")'
    raise ValueError(f"{spec.name}: type {spec.type} has no textual promotion form")


class PromotionError(Exception):
    """A promotion edit could not be generated safely."""


def plan_edits(
    overrides: dict[str, Any], read_file: Any,
) -> dict[str, str]:
    """Return {repo-relative path: new file text} for the overrides.

    ``read_file(path) -> str``. Raises PromotionError (nothing written) when a param is
    unmapped, a pattern does not match exactly once, or the value found differs from
    the catalog's current value (production drifted since the catalog).
    """
    cur = _pkg.current_values()
    texts: dict[str, str] = {}
    for name, v in overrides.items():
        spec = SPECS_BY_NAME.get(name)
        promo = PROMOTION_MAP.get(name)
        if spec is None or promo is None:
            raise PromotionError(f"{name}: not in the catalog")
        if promo.unmapped_reason:
            raise PromotionError(f"{name}: no automatic promotion — {promo.unmapped_reason}")
        err = _check_value(spec, v)
        if err:
            raise PromotionError(f"{name}: {err}")
        new = render_value(spec, v)
        for loc in promo.locations:
            text = texts.get(loc.file)
            if text is None:
                try:
                    text = read_file(loc.file)
                except OSError as exc:
                    raise PromotionError(f"{name}: cannot read {loc.file}: {exc}") from exc
            matches = list(re.finditer(loc.pattern, text))
            if len(matches) != 1:
                raise PromotionError(
                    f"{name}: {loc.file} {loc.symbol} matched {len(matches)} times "
                    "(expected exactly 1) — mapping out of date")
            m = matches[0]
            if not _equal(spec, _coerce(spec, m.group("value")), cur[name]):
                raise PromotionError(
                    f"{name}: {loc.file} {loc.symbol} is {m.group('value')!r}, catalog "
                    f"current is {cur[name]!r} — production drifted")
            s, e = m.span("value")
            texts[loc.file] = text[:s] + new + text[e:]
    for path, text in texts.items():
        if path.endswith(".py"):
            try:
                compile(text, path, "exec")
            except SyntaxError as exc:
                raise PromotionError(f"edit to {path} does not compile: {exc}") from exc
    return texts


def _check_revert_request(revert_to: dict[str, Any], promoted: dict[str, Any]) -> None:
    """Production must still hold the promoted values and every revert value must differ."""
    if not revert_to or set(revert_to) != set(promoted):
        raise PromotionError(f"revert values {sorted(revert_to)} must cover exactly the "
                             f"promoted parameters {sorted(promoted)}")
    cur = _pkg.current_values()
    for name, v in promoted.items():
        spec = SPECS_BY_NAME.get(name)
        if spec is None or name not in cur:
            raise PromotionError(f"{name}: not in the catalog")
        if not _equal(spec, v, cur[name]):
            raise PromotionError(f"{name}: production is {cur[name]!r}, not the promoted "
                                 f"{v!r} — drifted since the promotion; revert by hand")
        if _equal(spec, revert_to[name], v):
            raise PromotionError(f"{name}: revert value equals the promoted value")


def _check_restored_values(texts: dict[str, str], revert_to: dict[str, Any]) -> None:
    """After the revert edit every location reads the old value exactly once."""
    for name, v in revert_to.items():
        spec = SPECS_BY_NAME[name]
        for loc in PROMOTION_MAP[name].locations:
            found = list(re.finditer(loc.pattern, texts[loc.file]))
            if len(found) != 1 or not _equal(spec, _coerce(spec, found[0].group("value")), v):
                raise PromotionError(f"{name}: {loc.file} {loc.symbol} does not read the "
                                     "restored value after the revert edit")


def _reapply_promoted(path: str, text: str, promoted: dict[str, Any]) -> str:
    """``text`` with the promoted values written back at their locations in ``path``."""
    back = text
    for name, v in promoted.items():
        for loc in PROMOTION_MAP[name].locations:
            if loc.file != path:
                continue
            m = next(re.finditer(loc.pattern, back))
            s, e = m.span("value")
            back = back[:s] + render_value(SPECS_BY_NAME[name], v) + back[e:]
    return back


def plan_revert_edits(
    revert_to: dict[str, Any], promoted: dict[str, Any], read_file: Any,
) -> dict[str, str]:
    """Contract v1.7 revert: {path: new text} restoring ``revert_to`` (the old values)
    at exactly the promotion locations — the inverse of the promotion edit.

    Production must still hold the promoted values (catalog ``current`` == promoted and
    every location reads the promoted value), otherwise it drifted since the merge and the
    revert fails safe. After the edit every location must read the old value exactly once
    and nothing else in the file may change (checked by re-applying the promoted values to
    the reverted text, which must give back the original)."""
    _check_revert_request(revert_to, promoted)
    originals: dict[str, str] = {}

    def _read(path: str) -> str:
        if path not in originals:
            originals[path] = read_file(path)
        return originals[path]

    texts = plan_edits(revert_to, _read)
    _check_restored_values(texts, revert_to)
    # exact inverse: putting the promoted values back yields the original files
    for path, text in texts.items():
        if _reapply_promoted(path, text, promoted) != originals[path]:
            raise PromotionError(f"revert edit to {path} is not the exact inverse of the "
                                 "promotion (production formatting changed) — revert by hand")
    return texts


def _coerce(spec: ParamSpec, raw: str) -> Any:
    if spec.type == "enum":
        if raw == "None":
            return "none"
        m = re.fullmatch(r'Decimal\("([^"]+)"\)', raw)
        val = Decimal(m.group(1)) if m else None
        for label, v in spec.choice_values.items():
            if v is not None and v == val:
                return label
        return raw
    return int(raw) if spec.type == "int" else float(Decimal(raw))
