"""Engine feature detection, active specs and fidelity bracket corners."""

from __future__ import annotations

import ast
import dataclasses
import functools
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Patchable names (engine_features, fidelity_gaps, current_values) are looked up on the
# package at call time, so monkeypatching backtest.experiment_catalog.<name> still
# reaches every caller (as it did when the catalog was a single module).
from backtest import experiment_catalog as _pkg
from backtest.config import RunConfig, StrategyParams, production
from backtest.experiment_catalog.specs import PARAM_SPECS, ParamSpec

# the logger name of the former single-module catalog
logger = logging.getLogger("backtest.experiment_catalog")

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
_BACKTEST_DIR = Path(__file__).resolve().parents[1]  # backtest/ (this package's parent)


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
    f = features or _pkg.engine_features()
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
    f = features or _pkg.engine_features()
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
    f = features or _pkg.engine_features()
    if not f.fidelity_brackets:
        return None
    return [c.name for c in corner_set({}, f)]
