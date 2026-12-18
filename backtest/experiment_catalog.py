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

from __future__ import annotations

import ast
import dataclasses
import functools
import hashlib
import json
import logging
import math
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from backtest.config import RunConfig, StrategyParams, production

logger = logging.getLogger(__name__)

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

# ---------------------------------------------------------------------------
# Engine feature detection
# ---------------------------------------------------------------------------
#
# The catalog, its fidelity block and the runner's ambiguity modes are derived from what
# THIS tree's engine actually does, so the same runner code is honest both on an engine
# that models production entries as stop fills at the OR boundary (legacy) and on the
# live-parity entry path (backtest/live_entry.py, alt-backend #54). Detection is static
# (dataclass fields + AST of the engine sources): no engine import, no data access.

AMBIGUITY_MODES: tuple[str, ...] = ("conservative", "optimistic")  # contract v1.5
FILL_MODES: tuple[str, ...] = ("touch", "through")                  # contract v1.6
EXIT_ORDERS: tuple[str, ...] = ("stop_first", "target_first")       # contract v1.6
AGI_SIZINGS: tuple[str, ...] = ("off", "max_haircut")               # see BRACKET_DIMS
_BACKTEST_DIR = Path(__file__).resolve().parent


@dataclass(frozen=True)
class EngineFeatures:
    # StrategyParams.ambiguity_mode exists and the entry model accepts both readings
    ambiguity_mode: bool
    # production() runs the live-parity entry path (confirm + bounded limit + retest, RS /
    # range filters, historical macro calendar, point-in-time SMA200 / VIXY regime,
    # concurrent book sized at entry_limit / worst ETF fill)
    live_entry: bool
    # the entry path production() uses applies StrategyParams.dead_zone
    dead_zone_modelled: bool
    # contract v1.6: fill_mode / exit_order / agi_sizing brackets and the live daily-loss
    # entry block + flatten are modelled on the production path
    fidelity_brackets: bool = False
    # regime playbooks: RunConfig.playbook_when / playbook_set applied per session by
    # run_backtest (backtest/regime.py flags)
    playbooks: bool = False

    @property
    def ambiguity_modes(self) -> tuple[str, ...]:
        """The modes every arm must run under (empty: engine cannot resolve ambiguity)."""
        return AMBIGUITY_MODES if self.ambiguity_mode else ()


LEGACY_ENGINE = EngineFeatures(ambiguity_mode=False, live_entry=False, dead_zone_modelled=True)
LIVE_ENTRY_ENGINE = EngineFeatures(ambiguity_mode=True, live_entry=True,
                                   dead_zone_modelled=False)
BRACKETED_ENGINE = dataclasses.replace(LIVE_ENTRY_ENGINE, fidelity_brackets=True)
PLAYBOOK_ENGINE = dataclasses.replace(BRACKETED_ENGINE, playbooks=True)


def _parse(path: Path) -> ast.Module | None:
    try:
        return ast.parse(path.read_text())
    except (OSError, SyntaxError):
        return None


def _function(tree: ast.Module | None, name: str) -> ast.FunctionDef | None:
    if tree is None:
        return None
    return next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name),
                None)


def _reads_name(node: ast.AST | None, name: str) -> bool:
    """True if code under ``node`` reads ``name`` (attribute, variable or keyword)."""
    if node is None:
        return False
    for n in ast.walk(node):
        if (isinstance(n, ast.Attribute) and n.attr == name) or (
                isinstance(n, ast.Name) and n.id == name) or (
                isinstance(n, ast.keyword) and n.arg == name):
            return True
    return False


def _literal_tuple(tree: ast.Module | None, name: str) -> tuple[Any, ...]:
    if tree is None:
        return ()
    for n in tree.body:
        if isinstance(n, ast.Assign):
            targets, value = n.targets, n.value
        elif isinstance(n, ast.AnnAssign) and n.value is not None:
            targets, value = [n.target], n.value
        else:
            continue
        if any(isinstance(t, ast.Name) and t.id == name for t in targets):
            try:
                v = ast.literal_eval(value)
            except ValueError:
                return ()
            return tuple(v) if isinstance(v, (tuple, list)) else ()
    return ()


def detect_engine_features(backtest_dir: Path = _BACKTEST_DIR) -> EngineFeatures:
    """What the engine in ``backtest_dir`` models (see EngineFeatures)."""
    fields = {f.name for f in dataclasses.fields(StrategyParams)}
    engine = _parse(backtest_dir / "engine.py")
    live = _parse(backtest_dir / "live_entry.py")
    macro = _parse(backtest_dir / "macro_calendar.py")
    prod_day = _function(engine, "_run_day_production")
    live_entry = (
        production().params.entry_mode == "production_confirm_limit"
        and prod_day is not None
        and _function(live, "simulate_entries") is not None
        and _reads_name(prod_day, "simulate_entries")
        and _function(macro, "macro_blackout_event") is not None
        and {"max_open_positions", "vix_stress_reduction"} <= fields
    )
    modes = _literal_tuple(live, "AMBIGUITY_MODES")
    ambiguity = (
        live_entry
        and "ambiguity_mode" in fields
        and set(AMBIGUITY_MODES) <= set(modes)
        and _reads_name(prod_day, "ambiguity_mode")
    )
    if live_entry:
        dead_zone = _reads_name(prod_day, "dead_zone") or _reads_name(live, "dead_zone")
    else:
        dead_zone = _reads_name(engine, "dead_zone")
    bracket_fields = {"fill_mode", "exit_order", "agi_sizing", "daily_loss_limit_usd"}
    brackets = (
        ambiguity
        and bracket_fields <= fields
        and all(_reads_name(prod_day, n) for n in bracket_fields)
        and set(FILL_MODES) <= set(_literal_tuple(_parse(backtest_dir / "fills.py"),
                                                  "FILL_MODES"))
        and set(EXIT_ORDERS) <= set(_literal_tuple(_parse(backtest_dir / "fills.py"),
                                                   "EXIT_ORDERS"))
    )
    # Detection is static (names in the sources). A rename must not silently downgrade a
    # live-parity engine to legacy / arms-only results: warn whenever the live-parity
    # module exists but a capability it should provide is not detected.
    if (backtest_dir / "live_entry.py").exists():
        missing = [n for n, ok in (("live_entry", live_entry), ("ambiguity_mode", ambiguity),
                                   ("fidelity_brackets", brackets)) if not ok]
        if missing:
            logger.warning(
                "engine feature detection: %s exists but %s not detected (static AST "
                "check of engine.py / live_entry.py / fills.py / StrategyParams) — the "
                "runner falls back to fewer corners / provisional results; check for a "
                "renamed function, field or constant", backtest_dir / "live_entry.py",
                ", ".join(missing))
    playbooks = (
        live_entry
        and "playbook_when" in {f.name for f in dataclasses.fields(RunConfig)}
        and _reads_name(_function(engine, "run_backtest"), "playbook_when")
        and (backtest_dir / "regime.py").exists()
    )
    return EngineFeatures(ambiguity_mode=ambiguity, live_entry=live_entry,
                          dead_zone_modelled=dead_zone, fidelity_brackets=brackets,
                          playbooks=playbooks)


@functools.lru_cache(maxsize=1)
def _cached_features() -> EngineFeatures:
    return detect_engine_features()


def engine_features() -> EngineFeatures:
    """This tree's engine features (cached; tests monkeypatch this function)."""
    return _cached_features()


def active_specs(features: EngineFeatures | None = None) -> tuple[ParamSpec, ...]:
    """Catalog params this engine genuinely models (a param the production entry path
    ignores would give identical arms → a false NO_EFFECT)."""
    f = features or engine_features()
    return tuple(s for s in PARAM_SPECS if s.name != "dead_zone" or f.dead_zone_modelled)


# ---------------------------------------------------------------------------
# Fidelity bracket corners (contract v1.6)
# ---------------------------------------------------------------------------
#
# Each bracket dimension is an engine-vs-live unknown that 1-minute bars cannot resolve but
# that has a known pessimistic and optimistic reading. alt-agi accepts a verdict only when
# it agrees at every posted corner. Dimensions, (label, StrategyParams field, pessimistic,
# optimistic):
#   amb  ambiguity_mode  conservative / optimistic — crossing and 60 s confirmation inside
#        one bar, incl. which 09:35-bar crossings fall after the 09:35:30 arming
#        (backtest/live_entry.py)
#   fill fill_mode       through / touch — resting limits (entry limit, profit target) fill
#        only when price trades >= 1 tick through vs whenever the bar touches them
#   exit exit_order      stop_first / target_first — adverse vs favourable extreme first
#        inside a bar: stop vs target, breakeven trigger vs stop, and the daily-loss mark
#        (bar low vs bar high) (backtest/fills.py, engine._run_day_production)
#   agi  agi_sizing      max_haircut / off — live active_paper alt-agi sizing factors at
#        their floor vs inactive (no historical alt-agi records)
# Corner set (exact; bounded runtime instead of all 16 combinations):
#   1. all-pessimistic  "amb=conservative|fill=through|exit=stop_first|agi=max_haircut"
#      (top-level ``arms`` mirror this corner, back-compat)
#   2. all-optimistic   "amb=optimistic|fill=touch|exit=target_first|agi=off"
#   3. only when an override touches an exit parameter (EXIT_PARAMS), the other
#      exit_order with every other dimension pessimistic:
#                       "amb=conservative|fill=through|exit=target_first|agi=max_haircut"
#      (exit_order=stop_first with the rest pessimistic is corner 1)
# The extremes bracket each unknown one way at a time; mixed per-bar truths and the 12
# mixed combinations are not enumerated (documented limitation, same as v1.5).

BRACKET_DIMS: tuple[tuple[str, str, str, str], ...] = (
    ("amb", "ambiguity_mode", "conservative", "optimistic"),
    ("fill", "fill_mode", "through", "touch"),
    ("exit", "exit_order", "stop_first", "target_first"),
    ("agi", "agi_sizing", "max_haircut", "off"),
)
EXIT_PARAMS: frozenset[str] = frozenset(
    {"profit_target_r", "breakeven_at_r", "eod_exit_min_before_close"})
_DIM_VALUES: dict[str, tuple[str, ...]] = {
    "ambiguity_mode": AMBIGUITY_MODES, "fill_mode": FILL_MODES,
    "exit_order": EXIT_ORDERS, "agi_sizing": AGI_SIZINGS,
}


@dataclass(frozen=True)
class Corner:
    """One run setting of the bracket dimensions; ``settings`` = StrategyParams values."""
    name: str
    settings: tuple[tuple[str, str], ...]


def _corner(values: dict[str, str]) -> Corner:
    name = "|".join(f"{lab}={values[fld]}" for lab, fld, _, _ in BRACKET_DIMS)
    return Corner(name, tuple((fld, values[fld]) for _, fld, _, _ in BRACKET_DIMS))


PESSIMISTIC_CORNER = _corner({fld: p for _, fld, p, _ in BRACKET_DIMS})
OPTIMISTIC_CORNER = _corner({fld: o for _, fld, _, o in BRACKET_DIMS})


def corner_set(overrides: Any = None, features: EngineFeatures | None = None,
               ) -> tuple[Corner, ...]:
    """The corners every arm of a claim runs at; the first is the reference (``arms``).
    v1.6 engine: see the block comment above. v1.5 engine (ambiguity only): the two
    ambiguity modes, named "conservative" / "optimistic". Older: () = one plain run."""
    f = features or engine_features()
    if f.fidelity_brackets:
        pess = {fld: p for _, fld, p, _ in BRACKET_DIMS}
        opt = {fld: o for _, fld, _, o in BRACKET_DIMS}
        out = [pess, opt]
        if isinstance(overrides, dict) and EXIT_PARAMS & set(overrides):
            out.append({**pess, "exit_order": "target_first"})
        return tuple(_corner(v) for v in out)
    if f.ambiguity_mode:
        return tuple(Corner(m, (("ambiguity_mode", m),)) for m in AMBIGUITY_MODES)
    return ()


def required_corners(features: EngineFeatures | None = None) -> list[str] | None:
    """Catalog ``required_corners`` (alt-agi ExperimentCatalog: list[str], 2..16 unique
    names): the corners the runner posts for EVERY experiment — the all-pessimistic and
    all-optimistic extremes. alt-agi refuses a result missing any of them. None: engine
    without brackets (v1.5 modes / plain arms).

    TODO(contract): the exit_order corner the runner additionally posts for overrides of
    EXIT_PARAMS is posted but not declared required — declaring it needs a per-parameter
    required-corners field in alt-agi's catalog contract."""
    f = features or engine_features()
    if not f.fidelity_brackets:
        return None
    return [c.name for c in corner_set({}, f)]


# ---------------------------------------------------------------------------
# What may not be tuned, and why (verified against the code on origin/main)
# ---------------------------------------------------------------------------

_NB_COMMON: tuple[str, ...] = (
    "max_names_per_sector: live sector cap (RULE_MANIFEST max_names_per_sector, orb_scan / "
    "orb_full_universe); no sector reference in the backtest",
    "doubtful-tier size cut (alt-agi CandidateRanking tier; config flag)",
    "eligibility exclusions (HALTED / SPLIT_WITHIN_2_SESSIONS / ILLIQUID from alt-agi)",
    "event-calendar rules (alt-agi EventCalendar; log-only live)",
    "sector rotation filter (orb_universe, sector ETF vs 5-day SMA)",
    "opening_range_minutes: cache holds only the 09:30-09:35 opening bar",
    "premarket TradingView scan / 09:25 universe freeze: no historical scan; backtest "
    "ranks the full prefiltered universe (paper selection)",
    "IEX vs SIP RVOL: cache is SIP; live RVOL is an IEX ratio",
    "allow_short: live is long_only; borrow/locate costs are not modelled",
    "min_adv14 / min_atr14: applied once at download time (prefilter floors), not by "
    "the engine",
    "rvol_min < 1.0 and top_n > 20: minute bars cached only for the RVOL>=1 top-40",
    "stop_atr_fraction: engine uses the fixed 0.10 in alt_orb.stop_reference_price",
    "feed and cost model (commission/slippage): data and cost assumptions, not rules",
    "stop_mode: not evaluated in R units — the stop defines 1R, so a different stop "
    "changes the unit the primary metric (expectancy_r) is measured in",
    "risk_per_trade, max_symbol_notional_pct, liquidity_cap_pct, min_quantity: not "
    "evaluated in R units — position sizing scales P&L, not R per trade (caps and "
    "minimums only drop or shrink trades)",
)

_NB_LEGACY: tuple[str, ...] = (
    "regime haircut VIX stress / alt-agi direction / alt-agi tail factors (orb_entry); no "
    "historical VIX or alt-agi records in the cache",
    "bear_regime_reduction (SPY<SMA200 half size): the prefilter cache has no sma200 "
    "column, so the engine never detects a bear regime (no-op over 2016-2023)",
    "macro_blackout: app.orb_utilities FOMC/CPI/NFP date sets only cover 2026-2027 "
    "(no-op over 2016-2023)",
    "entry_mode production_confirm_limit, confirm_seconds, entry_ttl_seconds, "
    "entry_retest_ttl_seconds, entry limit cap (OR_high + 0.025*ATR; live retest entries "
    "rest at that limit and never chase, ETF-floor market orders are sized at the worst "
    "plausible fill): engine models every entry as a stop at the OR boundary, filling "
    "at the bar open when it gaps through",
    "rs_filter / rs_tolerance and range_filter (or_range_min_pct, "
    "or_range_max_atr_multiple): not implemented in the engine",
    "include_etf_floor: backtest appends SPY/QQQ with forced RVOL 1.0; live ranks them by "
    "real RVOL inside the universe",
    "max_portfolio_risk, max_leverage / cash, daily_loss_limit_usd: the engine simulates "
    "each candidate's trade to completion before the next (no concurrent positions), so "
    "cumulative caps and intraday loss limits are not modelled",
)

_NB_LIVE_ENTRY: tuple[str, ...] = (
    "entry path (60s confirm, bounded limit OR_high + 0.025*ATR, 600s retest, 2 attempts), "
    "rs_filter / range_filter, ETF floor, macro_blackout (historical FOMC/CPI/NFP dates), "
    "SPY<SMA200 and VIXY-stress haircut, concurrent book / max_portfolio_risk / "
    "max_open_positions: modelled like live (backtest/live_entry.py) but order-path code, "
    "not tunable constants",
    "confirm_seconds: the 1-minute bar model supports only the live 60 s",
    "regime haircut alt-agi direction / tail factors and the 85% heavy-deployment "
    "haircut (orb_entry.compute_entry_size, active_paper): no historical alt-agi records "
    "(see fidelity gaps)",
    "daily_loss_limit_usd: no flatten model (see fidelity gaps)",
)
_NB_LIVE_ENTRY_BRACKETED: tuple[str, ...] = _NB_LIVE_ENTRY[:-2] + (
    "regime haircut alt-agi direction / tail factors and the 85% heavy-deployment "
    "haircut (orb_entry.compute_entry_size, active_paper): no historical alt-agi records; "
    "bracketed by agi_sizing off / max_haircut, not tunable",
    "daily_loss_limit_usd: modelled like live in production() (Settings "
    "ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD default; realized gross + unrealized P&L at every "
    "bar boundary, breach blocks entries, cancels resting orders and sells every position "
    "at the next bar open); a dollar risk policy, not a tunable rule",
)
_NB_BRACKETS: tuple[str, ...] = (
    "fidelity brackets (contract v1.6): every arm runs at the all-pessimistic corner "
    "amb=conservative|fill=through|exit=stop_first|agi=max_haircut and the all-optimistic "
    "corner amb=optimistic|fill=touch|exit=target_first|agi=off; experiments overriding "
    "profit_target_r, breakeven_at_r or eod_exit_min_before_close also run "
    "amb=conservative|fill=through|exit=target_first|agi=max_haircut. alt-agi accepts a "
    "verdict only when every corner agrees. Bracketed this way: intra-bar entry "
    "ambiguity and the 09:35:30 arming instant (amb), touch vs through limit fills "
    "(fill), stop/target/breakeven/daily-loss-mark order inside a bar (exit), alt-agi "
    "active_paper sizing (agi). Mixed combinations are not enumerated",
    "account scale: every arm is sized at the live paper account equity pinned at the "
    "experiment's primary run (api pod GET /api/v1/live/account), compounding off; "
    "replications reuse the pin (the equity is part of baseline_digest). Accepted "
    "residual: live equity drift after the pin, bounded by the $500 daily loss limit per "
    "session and identical in both arms",
    "accepted limitation — partial limit fills: not modelled; a fill in 'through' mode "
    "means price traded past the limit, and size is capped at 1% of the opening-range "
    "volume, while R per trade does not depend on the filled quantity",
)
_NB_NO_DEAD_ZONE = (
    "dead_zone: the live-parity entry path has no dead-zone gate (live removed it "
    "2026-12-01), so a dead_zone override would not change the variant"
)

_NB_AMBIGUITY: tuple[str, ...] = (
    "intra-bar entry ambiguity (crossing / 60 s confirmation inside one 1-min bar): not "
    "resolvable from bars; every arm runs under ambiguity_mode conservative AND optimistic "
    "and alt-agi accepts a verdict only when both readings agree (contract v1.5). The two "
    "readings bracket each ambiguous bar; they do not enumerate mixed per-bar truths",
    "accepted limitation — cost model: identical commission/fee/slippage assumptions in "
    "both arms of a paired comparison",
)


def not_backtestable(features: EngineFeatures | None = None) -> tuple[str, ...]:
    f = features or engine_features()
    if f.live_entry:
        out = _NB_COMMON + (_NB_LIVE_ENTRY_BRACKETED if f.fidelity_brackets
                            else _NB_LIVE_ENTRY)
    else:
        out = _NB_COMMON + _NB_LEGACY
    if not f.dead_zone_modelled:
        out += (_NB_NO_DEAD_ZONE,)
    if f.fidelity_brackets:
        out += _NB_BRACKETS + _NB_AMBIGUITY[1:]
    elif f.ambiguity_mode:
        out += _NB_AMBIGUITY
    return out


# ---------------------------------------------------------------------------
# Fidelity: baseline (production() preset) vs live worker mismatches
# ---------------------------------------------------------------------------
#
# Status is "matched" only when no gap remains. A difference is listed as a gap when it
# can bias the PAIRED R comparison between baseline and variant (it affects the two arms
# differently for some catalog override); differences shown not to (identical in both
# arms) are accepted limitations in not_backtestable instead.

# Closed by the live-parity entry path (alt-backend #54).
_GAPS_LEGACY: tuple[str, ...] = (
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

# Remain on the live-parity entry path.
_GAPS_LIVE_ENTRY: tuple[str, ...] = (
    "limit fills: a limit fills whenever a 1-min bar's low touches it, in full; live "
    "fills depend on queue position and may be partial. Touch-only fills are adversely "
    "selected (price reached the limit and reversed), so the error correlates with the "
    "trade's outcome and differs between arms that take different entries",
    "OR finalization: live arms the crossing detector at 09:35:30 from the last trade's "
    "side; the backtest arms it at the 09:35 bar from its open and counts crossings in "
    "09:35:00-09:35:30, so first-minute entries differ from live and change the "
    "concurrent book every later sizing decision sees",
)

_GAP_NO_AMBIGUITY = (
    "intra-bar ambiguity: the engine has no ambiguity_mode, so ambiguous crossings / "
    "confirmations are resolved one way only and a verdict cannot be checked for "
    "robustness (alt-agi marks it provisional)"
)

# Both engines.
_GAPS_COMMON: tuple[str, ...] = (
    "daily loss limit: live blocks entries and flattens at -$500 session P&L "
    "(ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD default, realized + unrealized); production() "
    "keeps daily_loss_limit_usd=None, so losing days are not truncated — path-dependent, "
    "it binds differently for arms with different trades or exits",
    "exit intra-bar ordering: stop and target in the same bar → stop; breakeven trigger "
    "and stop in the same bar are resolved in a fixed order (trigger on the bar high, "
    "live checks the bid); ambiguity_mode covers entries only, so profit_target_r / "
    "breakeven_at_r variants carry a one-sided bias against a stop-or-EOD baseline",
    "universe: no historical TradingView premarket scan (live ranks ~30 premarket names, "
    "the backtest the full prefiltered universe, where the SPY/QQQ floor rarely reaches "
    "the top 20), SIP instead of the live IEX RVOL/stream, no max_names_per_sector cap — "
    "selection overrides (rvol_min, top_n, min_open_price) act on a different population "
    "than live",
    "alt-agi sizing: live active_paper applies the alt-agi direction / tail factors and the "
    "85% heavy-deployment haircut in compute_entry_size; the backtest passes "
    "gate_active=False, so quantities, min-quantity drops and portfolio-cap binding differ",
)


# v1.6 engine (fidelity brackets). Every difference above is now either bracketed (see
# BRACKET_DIMS: limit fills, 09:35:30 arming, exit intra-bar order, alt-agi sizing) or
# modelled (daily loss limit). What remains, and the parameters whose PAIRED comparison
# it can bias (strict: a gap that could bias it blocks the parameter):
#
# * universe_selection — no historical premarket TradingView scan (live freezes the top-N
#   out of ~30 premarket names, the backtest out of the full prefiltered universe), SIP
#   instead of IEX RVOL, no max_names_per_sector cap, ETF floor ranked differently. These
#   decide WHICH names are candidates. rvol_min / top_n / min_open_price change the
#   candidate set itself, and the names they add or drop are drawn from a different
#   population than live's (e.g. top_n 10 vs 20 differ in ranks 11-20 of the full
#   universe, not of the premarket list), so the measured delta is the delta on the wrong
#   marginal names -> blocks those three. Exit / timing parameters act on the same
#   candidate set in both arms; the population changes which trades the effect is averaged
#   over (external validity), not the pairing, so they are not blocked by it.
#
# * account scale -> modelled (not a gap): the runner sizes every arm at the live paper
#   account equity, pinned per experiment at its primary run (the api pod's read-only
#   GET /api/v1/live/account — the same Alpaca account equity live sizes from; no capital
#   ceiling is configured, so effective_equity = account equity), with compounding off, so
#   the absolute-dollar/share limits (-$500 daily loss, 5-share minimum, 1%-of-OR-volume
#   cap) bind relative to live's real size. Residual (accepted, identical in both arms):
#   the live equity drifts after the pin by the live P&L since then, at most the $500 daily
#   loss limit per session (0.5% of a $100k account), and within a session the backtest
#   book is marked like live (equity_start + realized + unrealized).
#   Before: it affected "all" (every parameter changes the dollar path those limits see).
#
# * 09:35:30 OR finalization -> bracketed by amb (not a gap). alt-agi active_paper sizing
#   -> bracketed by agi (it would otherwise affect "all": it changes quantities and so the
#   dollar loss limit, the 5-share minimum and the portfolio-risk / notional caps).
#   Re-verified against the deployed config (kube/configmap.yaml): ALT_AGI_CONSUMER_MODE=
#   active_paper with ALT_AGI_LEVERS_DISABLED="doubtful_sizing,predicted_return_scaling"
#   (the tier cuts are paused until measured; if re-enabled, this bracket no longer covers
#   live and needs tier modelling), so live's only active_paper
#   effects are the direction/tail factors (clamped to [0.5, 1] by the regime floor) and
#   the 85% heavy-deployment haircut — exactly the off / max_haircut range. Live keeps
#   ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD=500 (= the code default production() reads) and sets
#   no capital ceiling (effective_equity = account equity).
#
# * research_only (derived from PROMOTION_MAP): params whose live behaviour is not a
#   constant a promotion could edit (profit_target_r: live has no take-profit leg; rvol_min:
#   threshold shared with the unmodelled premarket scan) — a PROMOTABLE verdict could never
#   become a PR, and the backtest models behaviour live does not have.
#
# Hence fidelity_ok: entry_cutoff_min_before_close, eod_exit_min_before_close,
# breakeven_at_r. Not ok: rvol_min, top_n, min_open_price (universe), profit_target_r
# (research_only).

_GAPS_BRACKETED: tuple[tuple[str, str, Any], ...] = (
    ("universe_selection",
     "universe: no historical TradingView premarket scan (live ranks ~30 premarket names, "
     "the backtest the full prefiltered universe), SIP instead of the live IEX RVOL, no "
     "max_names_per_sector cap, ETF floor ranked differently — selection overrides "
     "(rvol_min, top_n, min_open_price) add or drop names from a different population "
     "than live, so their paired delta is measured on the wrong marginal names",
     ("rvol_min", "top_n", "min_open_price")),
)


def _legacy_gap_dicts(texts: tuple[str, ...]) -> list[dict[str, Any]]:
    """Pre-v1.6 engines: every gap is unbracketed and treated as affecting all params."""
    return [{"id": f"gap-{i + 1}", "description": t, "affects": "all"}
            for i, t in enumerate(texts)]


def _research_only_gap(active: set[str]) -> dict[str, Any] | None:
    """Params with no live counterpart a promotion could edit (PROMOTION_MAP unmapped):
    the backtest models something live does not do (e.g. a take-profit leg — live
    exit_rule is stop_or_eod, alt_orb RULE_MANIFEST), so a verdict can never become a
    promotion PR. They are research-only: fidelity_ok=false -> always provisional."""
    names = [s.name for s in PARAM_SPECS
             if s.name in active and PROMOTION_MAP[s.name].unmapped_reason]
    if not names:
        return None
    why = "; ".join(f"{n}: {PROMOTION_MAP[n].unmapped_reason}" for n in names)
    return {"id": "research_only",
            "description": ("research-only (no live code path a promotion could set, so "
                            "the backtest models behaviour live does not have and no "
                            "verdict can become a PR): " + why)[:1000],
            "affects": names}


def fidelity_gaps(features: EngineFeatures | None = None) -> list[dict[str, Any]]:
    """Unbracketed engine-vs-live gaps, contract v1.6 shape {id, description, affects}."""
    f = features or engine_features()
    if not f.live_entry:
        return _legacy_gap_dicts(_GAPS_LEGACY + _GAPS_COMMON)
    if not f.fidelity_brackets:
        return _legacy_gap_dicts(
            _GAPS_LIVE_ENTRY + (() if f.ambiguity_mode else (_GAP_NO_AMBIGUITY,))
            + _GAPS_COMMON)
    active = {s.name for s in active_specs(f)}
    out: list[dict[str, Any]] = []
    for gid, text, affects in _GAPS_BRACKETED:
        aff: Any = affects if affects == "all" else [n for n in affects if n in active]
        out.append({"id": gid, "description": text, "affects": aff})
    ro = _research_only_gap(active)
    if ro is not None:
        out.append(ro)
    pb = _promoted_playbook_gap(active)
    if pb is not None:
        out.append(pb)
    return out


def _promoted_playbook_gap(active: set[str]) -> dict[str, Any] | None:
    """Live applies promoted regime playbooks (RULE_MANIFEST["regime_playbooks"], first
    matching condition per session); the backtest preset does not model them. Once one is
    promoted, every arm's baseline differs from live on those regime sessions for the
    playbook parameters, so they are no longer fidelity_ok."""
    try:
        from app.research.alt_orb import RULE_MANIFEST  # noqa: PLC0415
        books = RULE_MANIFEST.get("regime_playbooks", ({},))[0]
    except Exception:  # noqa: BLE001 — no live manifest → nothing promoted
        return None
    if not books:
        return None
    return {"id": "promoted_playbooks",
            "description": ("live applies promoted regime playbooks "
                            f"({', '.join(sorted(books))}; first matching condition per session) "
                            "that the backtest preset does not model: on those regime sessions "
                            "the baseline differs from live for the playbook parameters")[:1000],
            "affects": [p for p in PLAYBOOK_PARAMS if p in active]}


def fidelity(features: EngineFeatures | None = None) -> dict[str, Any]:
    gaps = fidelity_gaps(features)
    return {"status": "partial" if gaps else "matched", "gaps": gaps}


def param_fidelity_ok(name: str, fid: dict[str, Any]) -> bool:
    """v1.6: True iff no unbracketed gap affects the parameter."""
    return not any(g["affects"] == "all" or name in g["affects"] for g in fid["gaps"])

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


# ---------------------------------------------------------------------------
# Regime playbooks (variant.playbook = {"when": <condition>, "set": {param: value}})
# ---------------------------------------------------------------------------
#
# A playbook changes 1-3 parameters only on sessions where a regime condition holds. The
# runner measures both arms on those sessions only. Only parameters that are fidelity_ok
# AND that the live worker can switch per session (app/research/alt_orb.py
# PLAYBOOK_RULES via apply_session_playbook) are allowed, so a passing playbook can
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
    f = features or engine_features()
    if not f.playbooks:
        return []
    fid = fid if fid is not None else fidelity(f)
    names = {s.name for s in active_specs(f)}
    return [p for p in PLAYBOOK_PARAMS if p in names and param_fidelity_ok(p, fid)]


def playbook_block(fid: dict[str, Any] | None = None,
                   features: EngineFeatures | None = None) -> dict[str, Any] | None:
    """The catalog's ``playbook`` block, or None on an engine without playbooks."""
    from backtest.regime import CONDITION_DESCRIPTIONS, CONDITIONS  # noqa: PLC0415

    f = features or engine_features()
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
    cur = current_values(base)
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
    # live orb_eod reads these via alt_orb._ENTRY_CUTOFF_DELTA / EOD_LIQUIDATION_DELTA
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
    if not revert_to or set(revert_to) != set(promoted):
        raise PromotionError(f"revert values {sorted(revert_to)} must cover exactly the "
                             f"promoted parameters {sorted(promoted)}")
    cur = current_values()
    for name, v in promoted.items():
        spec = SPECS_BY_NAME.get(name)
        if spec is None or name not in cur:
            raise PromotionError(f"{name}: not in the catalog")
        if not _equal(spec, v, cur[name]):
            raise PromotionError(f"{name}: production is {cur[name]!r}, not the promoted "
                                 f"{v!r} — drifted since the promotion; revert by hand")
        if _equal(spec, revert_to[name], v):
            raise PromotionError(f"{name}: revert value equals the promoted value")
    originals: dict[str, str] = {}

    def _read(path: str) -> str:
        if path not in originals:
            originals[path] = read_file(path)
        return originals[path]

    texts = plan_edits(revert_to, _read)
    for name, v in revert_to.items():
        spec = SPECS_BY_NAME[name]
        for loc in PROMOTION_MAP[name].locations:
            found = list(re.finditer(loc.pattern, texts[loc.file]))
            if len(found) != 1 or not _equal(spec, _coerce(spec, found[0].group("value")), v):
                raise PromotionError(f"{name}: {loc.file} {loc.symbol} does not read the "
                                     "restored value after the revert edit")
    # exact inverse: putting the promoted values back yields the original files
    for path, text in texts.items():
        back = text
        for name, v in promoted.items():
            for loc in PROMOTION_MAP[name].locations:
                if loc.file != path:
                    continue
                m = next(re.finditer(loc.pattern, back))
                s, e = m.span("value")
                back = back[:s] + render_value(SPECS_BY_NAME[name], v) + back[e:]
        if back != originals[path]:
            raise PromotionError(f"revert edit to {path} is not the exact inverse of the "
                                 "promotion (production formatting changed) — revert by hand")
    return texts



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
