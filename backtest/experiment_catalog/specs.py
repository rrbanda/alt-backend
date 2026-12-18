"""Catalog parameter specs, value conversion and per-value checks."""

from __future__ import annotations

import dataclasses
import math
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from backtest.config import StrategyParams

CATALOG_SCHEMA = "alt-backend-experiment-catalog/1"
ENGINE = "alt-backend backtest"
BASE_PRESET = "production"
DATA_WINDOW = {"start": "2016-01-04", "end": "2023-02-28"}
MIN_OVERRIDES = 1
MAX_OVERRIDES = 3
MAX_DEAD_ZONE_MINUTES = 120
_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


@dataclass(frozen=True)
class ParamSpec:
    name: str
    type: str  # float | int | bool | enum | time_range|null
    description: str
    # numeric types: inclusive bounds; time_range|null: earliest / latest "HH:MM"
    min: float | int | str | None = None
    max: float | int | str | None = None
    max_minutes: int | None = None  # time_range|null only: longest allowed span
    choices: tuple[str, ...] | None = None
    # enum only: choice label → StrategyParams value
    choice_values: dict[str, Any] = field(default_factory=dict)


def _dec_choices(labels: tuple[str, ...]) -> dict[str, Any]:
    return {lab: (None if lab == "none" else Decimal(lab)) for lab in labels}


_PT_CHOICES = ("none", "1.0", "1.5", "2.0", "3.0", "5.0", "10.0")
_BE_CHOICES = ("none", "0.5", "1.0", "1.5", "2.0")

PARAM_SPECS: tuple[ParamSpec, ...] = (
    ParamSpec(
        "rvol_min", "float",
        "Minimum opening-range RVOL (09:30-09:35 volume / 14-session average) for a "
        "candidate. Paper floor is 1.0 and selection is rank-based top-N; >= 1.0 only "
        "(minute-bar cache covers the RVOL>=1 top-40).",
        min=1.0, max=5.0,
    ),
    ParamSpec(
        "top_n", "int",
        "Number of highest-RVOL bullish candidates frozen at 09:35. <= 20 only "
        "(minute-bar cache covers the top-40 of both directions).",
        min=5, max=20,
    ),
    ParamSpec(
        "min_open_price", "float",
        "Minimum unadjusted 09:30 open price (USD). Can only be raised above the $5 "
        "published floor (prefilter cache floor is fixed).",
        min=5.0, max=50.0,
    ),
    ParamSpec(
        "dead_zone", "time_range|null",
        "No new entries while the 1-min bar's ET open time is in [start, end). null = no "
        "dead zone (production: removed from live 2026-12-01). Both times within "
        "[min, max], start < end, at most max_minutes long. Testable only: no live code "
        "path reads a dead zone, so a passing result needs new entry-gate code (no "
        "automatic PR).",
        min="09:35", max="15:55", max_minutes=MAX_DEAD_ZONE_MINUTES,
    ),
    ParamSpec(
        "entry_cutoff_min_before_close", "int",
        "No new entries in the last N minutes of the session (>= the EOD-exit window).",
        min=30, max=180,
    ),
    ParamSpec(
        "eod_exit_min_before_close", "int",
        "Flatten all positions N minutes before the close (exit at that bar's open).",
        min=5, max=30,
    ),
    ParamSpec(
        "profit_target_r", "enum",
        "Profit target in R (none = hold to stop or EOD, live exit_rule=stop_or_eod; the "
        "paper's 5-min ORB used 10R). Promotion needs order-path code (no automatic PR).",
        choices=_PT_CHOICES, choice_values=_dec_choices(_PT_CHOICES),
    ),
    ParamSpec(
        "breakeven_at_r", "enum",
        "Move the stop to entry once price reaches this R (none = never; live "
        "RULE_MANIFEST breakeven_at_r, checked by the monitor on the bid; the backtest "
        "resolves the trigger from 1-min bars, see fidelity).",
        choices=_BE_CHOICES, choice_values=_dec_choices(_BE_CHOICES),
    ),
)
SPECS_BY_NAME: dict[str, ParamSpec] = {s.name: s for s in PARAM_SPECS}

assert all(f in {x.name for x in dataclasses.fields(StrategyParams)} for f in SPECS_BY_NAME)

# ---------------------------------------------------------------------------
# Value conversion
# ---------------------------------------------------------------------------


def _json_value(spec: ParamSpec, value: Any) -> Any:
    """StrategyParams value → catalog/JSON value."""
    if spec.type == "enum":
        for label, v in spec.choice_values.items():
            if v == value:
                return label
        raise ValueError(f"{spec.name}: current value {value!r} not among choices")
    if spec.type == "time_range|null":
        return None if value is None else [str(value[0]), str(value[1])]
    if spec.type == "bool":
        return bool(value)
    if spec.type == "int":
        return int(value)
    return float(value)


def _params_value(spec: ParamSpec, json_value: Any) -> Any:
    """Validated catalog/JSON value → StrategyParams value."""
    if spec.type == "enum":
        return spec.choice_values[json_value]
    if spec.type == "time_range|null":
        return None if json_value is None else (json_value[0], json_value[1])
    if spec.type == "float":
        return Decimal(str(json_value))
    if spec.type == "int":
        return int(json_value)
    return bool(json_value)



# ---------------------------------------------------------------------------
# Override validation (defense in depth — alt-agi validates first)
# ---------------------------------------------------------------------------


def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _check_value(spec: ParamSpec, v: Any) -> str | None:
    t = spec.type
    if t == "bool":
        return None if isinstance(v, bool) else "must be a boolean"
    if t == "int":
        if isinstance(v, bool) or not isinstance(v, int):
            return "must be an integer"
    elif t == "float":
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return "must be a number"
        if not math.isfinite(float(v)):
            return "must be finite"
    elif t == "enum":
        assert spec.choices is not None
        return None if isinstance(v, str) and v in spec.choices else (
            f"must be one of {list(spec.choices)}")
    elif t == "time_range|null":
        if v is None:
            return None
        if (not isinstance(v, (list, tuple)) or len(v) != 2
                or not all(isinstance(x, str) and _HHMM.match(x) for x in v)):
            return 'must be null or ["HH:MM","HH:MM"]'
        a, b = _minutes(v[0]), _minutes(v[1])
        lo, hi = str(spec.min or "00:00"), str(spec.max or "23:59")
        if not (_minutes(lo) <= a < b <= _minutes(hi)):
            return f"must satisfy {lo} <= start < end <= {hi}"
        if spec.max_minutes is not None and b - a > spec.max_minutes:
            return f"must span at most {spec.max_minutes} minutes"
        return None
    else:  # pragma: no cover — catalog bug
        return f"unknown type {t}"
    # numeric bounds
    if isinstance(spec.min, (int, float)) and v < spec.min:
        return f"must be >= {spec.min}"
    if isinstance(spec.max, (int, float)) and v > spec.max:
        return f"must be <= {spec.max}"
    return None


def _equal(spec: ParamSpec, a: Any, b: Any) -> bool:
    if spec.type == "float":
        try:
            return Decimal(str(a)) == Decimal(str(b))
        except InvalidOperation:
            return False
    if spec.type == "time_range|null":
        return (None if a is None else list(a)) == (None if b is None else list(b))
    return bool(a == b)
