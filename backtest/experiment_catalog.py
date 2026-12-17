"""Experiment parameter catalog — what an agent-proposed experiment may change.

The catalog is the allowlist the alt-agi experiment loop validates proposals against
(contract: /v1/experiments/catalog). Every entry is a ``StrategyParams`` field that the
backtest engine (backtest/engine.py) genuinely models AND that the cached data
(backtest_data/, 2016-01-04 → 2023-02-28) can support over its whole range. Everything
else production does is listed in ``NOT_BACKTESTABLE`` with the reason.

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

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from backtest.config import RunConfig, StrategyParams, production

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
    min: float | int | None = None
    max: float | int | None = None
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
        "dead zone (production: removed from live 2026-12-01). Both times 09:35-15:55, "
        "start < end, <= 120 minutes. Testable only: no live code path reads a dead zone, "
        "so a passing result needs new entry-gate code (no automatic PR).",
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
        "stop_mode", "enum",
        "Initial stop: or_low = opening-range low (live); atr_fraction = 0.10*ATR14 below "
        "the fill (alt_orb.stop_reference_price; the fraction itself is fixed). Promotion "
        "needs order-path code (no automatic PR).",
        choices=("or_low", "atr_fraction"),
        choice_values={"or_low": "or_low", "atr_fraction": "atr_fraction"},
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
        "triggers on the 1-min bar high).",
        choices=_BE_CHOICES, choice_values=_dec_choices(_BE_CHOICES),
    ),
    ParamSpec(
        "risk_per_trade", "float",
        "Planned stop-risk per trade as a fraction of equity (paper 1%).",
        min=0.001, max=0.01,
    ),
    ParamSpec(
        "max_symbol_notional_pct", "float",
        "Max notional per symbol as a fraction of equity (one trade per symbol per day, so "
        "the per-trade cap is modelled exactly).",
        min=0.02, max=0.25,
    ),
    ParamSpec(
        "liquidity_cap_pct", "float",
        "Max shares as a fraction of the 09:30-09:35 share volume (backtest uses SIP "
        "volume; live estimates full-market volume from IEX).",
        min=0.0025, max=0.05,
    ),
    ParamSpec(
        "min_quantity", "int",
        "Skip trades whose final quantity is below this many shares.",
        min=1, max=50,
    ),
)
SPECS_BY_NAME: dict[str, ParamSpec] = {s.name: s for s in PARAM_SPECS}

# Verified against the code on origin/main (see module docstring for data reasons).
NOT_BACKTESTABLE: tuple[str, ...] = (
    "max_names_per_sector: live sector cap (RULE_MANIFEST max_names_per_sector, orb_scan / "
    "orb_full_universe); no sector reference in the backtest",
    "regime haircut VIX stress / alt-agi direction / alt-agi tail factors (orb_entry); no "
    "historical VIX or alt-agi records in the cache",
    "bear_regime_reduction (SPY<SMA200 half size): the prefilter cache has no sma200 "
    "column, so the engine never detects a bear regime (no-op over 2016-2023)",
    "macro_blackout: app.orb_utilities FOMC/CPI/NFP date sets only cover 2026-2027 "
    "(no-op over 2016-2023)",
    "doubtful-tier size cut (alt-agi CandidateRanking tier; config flag)",
    "eligibility exclusions (HALTED / SPLIT_WITHIN_2_SESSIONS / ILLIQUID from alt-agi)",
    "event-calendar rules (alt-agi EventCalendar; log-only live)",
    "sector rotation filter (orb_universe, sector ETF vs 5-day SMA)",
    "opening_range_minutes: cache holds only the 09:30-09:35 opening bar",
    "premarket TradingView scan / 09:25 universe freeze: no historical scan; backtest "
    "ranks the full prefiltered universe (paper selection)",
    "IEX vs SIP RVOL: cache is SIP; live RVOL is an IEX ratio",
    "entry_mode production_confirm_limit, confirm_seconds, entry_ttl_seconds, "
    "entry_retest_ttl_seconds, entry limit cap (OR_high + 0.025*ATR; live retest entries "
    "rest at that limit and never chase, ETF-floor market orders are sized at the worst "
    "plausible fill): engine models every entry as a stop at the OR boundary, filling "
    "at the bar open when it gaps through",
    "rs_filter / rs_tolerance and range_filter (or_range_min_pct, "
    "or_range_max_atr_multiple): not implemented in the engine",
    "allow_short: live is long_only; borrow/locate costs are not modelled",
    "include_etf_floor: backtest appends SPY/QQQ with forced RVOL 1.0; live ranks them by "
    "real RVOL inside the universe",
    "min_adv14 / min_atr14: applied once at download time (prefilter floors), not by "
    "the engine",
    "rvol_min < 1.0 and top_n > 20: minute bars cached only for the RVOL>=1 top-40",
    "max_portfolio_risk, max_leverage / cash, daily_loss_limit_usd: the engine simulates "
    "each candidate's trade to completion before the next (no concurrent positions), so "
    "cumulative caps and intraday loss limits are not modelled",
    "stop_atr_fraction: engine uses the fixed 0.10 in alt_orb.stop_reference_price",
    "feed and cost model (commission/slippage): data and cost assumptions, not rules",
)


# Baseline (production() preset) vs live worker mismatches, verified against origin/main.
# Single source for the catalog's "fidelity" block; empty → status "matched".
FIDELITY_GAPS: tuple[str, ...] = (
    "entry: backtest fills a stop at the OR boundary (bar open on a gap through); live "
    "uses a 60s confirm + bounded limit (OR_high + 0.025*ATR) and retest entries rest "
    "at that limit up to 600s, never chasing",
    "rs_filter / range_filter: True in production() but not applied by the engine; live "
    "applies the SPY relative-strength check and is_range_valid",
    "macro_blackout: FOMC/CPI/NFP date sets cover only 2026-2027, so the blackout never "
    "fires over the 2016-2023 cache",
    "bear_regime_reduction: prefilter cache has no sma200 column, so the SPY<SMA200 "
    "half-size haircut never applies",
    "risk sizing: backtest sizes from OR_high (worst entry); live sizes from entry_limit "
    "(OR_high + 0.025*ATR)",
    "ETF floor sizing: live sizes ETF market orders at the worst plausible fill (last + "
    "buffer); backtest sizes at OR_high",
)


def fidelity() -> dict[str, Any]:
    gaps = list(FIDELITY_GAPS)
    return {"status": "partial" if gaps else "matched", "gaps": gaps}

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


def current_values(base: RunConfig | None = None) -> dict[str, Any]:
    params = (base or production()).params
    return {s.name: _json_value(s, getattr(params, s.name)) for s in PARAM_SPECS}


def build_catalog(engine_ref: str = "unknown", base: RunConfig | None = None) -> dict[str, Any]:
    """The catalog document published to PUT /v1/experiments/catalog."""
    cur = current_values(base)
    params: list[dict[str, Any]] = []
    for s in PARAM_SPECS:
        entry: dict[str, Any] = {
            "name": s.name, "type": s.type, "current": cur[s.name],
            "description": s.description,
        }
        if s.min is not None:
            entry["min"] = s.min
        if s.max is not None:
            entry["max"] = s.max
        if s.choices is not None:
            entry["choices"] = list(s.choices)
        params.append(entry)
    doc: dict[str, Any] = {
        "engine": ENGINE,
        "base_preset": BASE_PRESET,
        "data_window": dict(DATA_WINDOW),
        "params": params,
        "not_backtestable": list(NOT_BACKTESTABLE),
        "fidelity": fidelity(),
    }
    doc["catalog_version"] = catalog_version(doc)
    doc["engine_ref"] = engine_ref
    return doc


def catalog_version(doc: dict[str, Any]) -> str:
    """sha256 over the canonical catalog content (engine_ref excluded, so the version
    only changes when parameters, bounds, current values or caveats change)."""
    canon = {k: doc[k] for k in ("engine", "base_preset", "data_window", "params",
                                 "not_backtestable", "fidelity") if k in doc}
    blob = json.dumps(canon, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()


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
        if not (_minutes("09:35") <= a < b <= _minutes("15:55")):
            return "must satisfy 09:35 <= start < end <= 15:55"
        if b - a > MAX_DEAD_ZONE_MINUTES:
            return f"must span at most {MAX_DEAD_ZONE_MINUTES} minutes"
        return None
    else:  # pragma: no cover — catalog bug
        return f"unknown type {t}"
    # numeric bounds
    if spec.min is not None and v < spec.min:
        return f"must be >= {spec.min}"
    if spec.max is not None and v > spec.max:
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
        err = _check_value(spec, v)
        if err:
            errors.append(f"{name}: {err}")
            continue
        if _equal(spec, v, cur[name]):
            errors.append(f"{name}: equals the current production value")
            continue
        out[name] = _params_value(spec, v)
    return (out if not errors else {}), errors


def build_run_config(
    overrides: dict[str, Any] | None, start: date, end: date, name: str,
) -> RunConfig:
    """production() over [start, end] with the validated overrides applied.

    ``overrides`` are raw (JSON) values; they are re-validated here so nothing reaches
    the engine without passing the catalog. ``None``/{} → the baseline.
    """
    base = production(name=name, start=start, end=end)
    if not overrides:
        return base
    values, errors = validate_overrides(overrides, base)
    if errors:
        raise ValueError("invalid overrides: " + "; ".join(errors))
    return dataclasses.replace(base, params=dataclasses.replace(base.params, **values))


assert all(f in {x.name for x in dataclasses.fields(StrategyParams)} for f in SPECS_BY_NAME)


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
_PF = "app/research/orb_portfolio.py"


def _rm(key: str, decimal: bool, multiline_open: bool = False) -> Location:
    ws = r"\s*" if multiline_open else ""
    if decimal:
        pat = rf'"{key}":\s*\({ws}\s*Decimal\("(?P<value>[^"]+)"\)'
    else:
        pat = rf'"{key}":\s*\({ws}\s*(?P<value>\d+),'
    return Location(_AO, f'RULE_MANIFEST["{key}"]', pat)


PROMOTION_MAP: dict[str, Promotion] = {
    "rvol_min": Promotion((_rm("rvol_threshold", True),)),
    "top_n": Promotion((
        _rm("candidate_count", False),
        Location("app/orb_or_collection.py", "top20 = candidates_raw[:N]",
                 r"top20 = candidates_raw\[:(?P<value>\d+)\]"),
    )),
    "min_open_price": Promotion((_rm("universe_price_min", True),)),
    # live orb_eod reads these via alt_orb._ENTRY_CUTOFF_DELTA / EOD_LIQUIDATION_DELTA
    "entry_cutoff_min_before_close": Promotion((_rm("entry_cutoff_min_before_close", False),)),
    "eod_exit_min_before_close": Promotion((_rm("eod_liquidation_min_before_close", False),)),
    # live orb_stops._check_and_move_breakeven reads RULE_MANIFEST["breakeven_at_r"]
    "breakeven_at_r": Promotion((Location(
        _AO, 'RULE_MANIFEST["breakeven_at_r"]',
        r'"breakeven_at_r":\s*\(\s*(?P<value>None|Decimal\("[^"]+"\)),'),)),
    "risk_per_trade": Promotion((
        Location(_PF, "RISK_PER_TRADE",
                 r'(?m)^RISK_PER_TRADE = Decimal\("(?P<value>[^"]+)"\)'),
        _rm("risk_per_trade_pct", True),
    )),
    "max_symbol_notional_pct": Promotion((
        Location(_PF, "MAX_SYMBOL_NOTIONAL",
                 r'(?m)^MAX_SYMBOL_NOTIONAL = Decimal\(\s*"(?P<value>[^"]+)"\s*\)'),
        _rm("max_symbol_notional_pct", True, multiline_open=True),
    )),
    "liquidity_cap_pct": Promotion((
        Location(_PF, "LIQUIDITY_CAP_PCT",
                 r'(?m)^LIQUIDITY_CAP_PCT = Decimal\("(?P<value>[^"]+)"\)'),
        _rm("liquidity_cap_pct", True),
    )),
    "min_quantity": Promotion((
        Location("app/orb_entry.py", "_MIN_QUANTITY",
                 r"(?m)^_MIN_QUANTITY = (?P<value>\d+)\b"),
        Location("backtest/config.py", "production() min_quantity",
                 r"min_quantity=(?P<value>\d+),"),
    )),
    "dead_zone": Promotion(unmapped_reason=(
        "no live code path reads a dead zone (removed from live 2026-12-01); promoting "
        "needs new entry-gate code")),
    "stop_mode": Promotion(unmapped_reason=(
        "live stop is hard-coded alt_orb.stop_at_or_low in orb_or_collection.py; "
        "switching modes needs order-path code")),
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
    cur = current_values()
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
