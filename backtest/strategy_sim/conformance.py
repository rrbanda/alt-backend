"""Strategy conformance kit (ADR-010 §3): the gates every strategy passes before a trial.

1. **Purity** (static, AST): imports only from an allowlist; no I/O, clock, randomness,
   reflection, dunder access or private attributes of other objects (a strategy can't reach
   behind ``MarketView`` to the panel).
2. **Determinism:** two fresh instances on the same panel make identical decisions.
3. **No look-ahead:** scaling every bar after day D by random noise leaves every decision up to
   D unchanged.
4. **Test vectors:** the example days of the approved spec reproduce (format below).
5. **Digest stability** across constructions, and a **runtime budget** per ``decide``.

Checks 2, 3 and 5 run the real simulator on a seeded synthetic panel. The kit is what the
sandboxed trial runner runs first, and what ``tests/strategy_conformance`` runs on every
registered strategy.

Test vectors (``test_vectors.json`` / StrategySpec ``test_vectors``)::

    {"vectors": [{
        "name": "both sleeves up",
        "day": "2024-05-30",                      # decision day (a weekday)
        "instruments": {"SPY": SERIES, "IEF": SERIES},
        "stocks": {"ABC": SERIES},               # optional, offered as the stock universe
        "cash": 25000,                            # optional, default 25000 (an empty book)
        "expect": {"rebalance": {"SPY": 0.6, "IEF": 0.4}}
    }]}

``SERIES`` is a list of closes (oldest first, ending on ``day``) or a generator
``{"linear": [start, step, n]}`` / ``{"geometric": [start, daily_rate, n]}``, optionally with
``"then": [closes...]`` appended. ``expect`` keys, each optional: ``rebalance`` (weights,
compared to 1e-9), ``enter`` (ordered symbols), ``exit`` (symbols, any order),
``no_decision: true``. Sessions are weekdays; the calendar runs 40 sessions past ``day``.
"""

from __future__ import annotations

import ast
import json
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd

from app.strategy_sdk import (
    Bars,
    BookView,
    Calendar,
    Decisions,
    MarketView,
    Strategy,
)
from backtest.strategy_sim.simulator import Costs, simulate
from backtest.strategy_sim.synthetic import perturb_after, synthetic_panel
from backtest.swing.data import Panel

Factory = Callable[[], Strategy]

ALLOWED_MODULES = frozenset({"__future__", "math", "decimal", "dataclasses", "enum", "typing",
                             "statistics", "collections.abc", "app.strategy_sdk"})
FORBIDDEN_NAMES = frozenset({
    "open", "eval", "exec", "compile", "__import__", "globals", "locals", "vars", "input",
    "breakpoint", "getattr", "setattr", "delattr", "memoryview", "exit", "quit", "help",
    "__builtins__", "__loader__", "__spec__", "__file__", "__name__", "object",
})
ALLOWED_DUNDERS = frozenset({"__init__", "__post_init__"})
SIM_COSTS = Costs(Decimal("0.0015"), Decimal("0.0002"))
SIM_WINDOW = ("2016-02-01", "2018-12-31")
MAX_MEAN_DECIDE_MS = 50.0


@dataclass(frozen=True)
class CheckResult:
    name: str
    passed: bool
    detail: str = ""


@dataclass
class ConformanceReport:
    strategy_id: str
    digest: str
    checks: list[CheckResult] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks)

    def to_json(self) -> dict[str, Any]:
        return {"strategy_id": self.strategy_id, "digest": self.digest, "passed": self.passed,
                "checks": [asdict(c) for c in self.checks]}


# ── serialization ─────────────────────────────────────────────────────────────

def _plain(v: object) -> object:
    if is_dataclass(v) and not isinstance(v, type):
        return {f: _plain(getattr(v, f)) for f in v.__dataclass_fields__}
    if isinstance(v, Mapping):
        return {str(k): _plain(x) for k, x in sorted(v.items(), key=lambda kv: str(kv[0]))}
    if isinstance(v, list | tuple):
        return [_plain(x) for x in v]
    if isinstance(v, Decimal | date):
        return str(v)
    return v


def decisions_to_json(d: Decisions) -> dict[str, Any]:
    out = _plain(d)
    assert isinstance(out, dict)
    return out


# ── 1. purity ─────────────────────────────────────────────────────────────────

def _module_allowed(module: str, package: str | None) -> bool:
    if module in ALLOWED_MODULES or module.startswith("app.strategy_sdk."):
        return True
    return package is not None and (module == package or module.startswith(package + "."))


class _PurityVisitor(ast.NodeVisitor):
    def __init__(self, package: str | None) -> None:
        self.package = package
        self.problems: list[str] = []

    def _bad(self, node: ast.AST, msg: str) -> None:
        self.problems.append(f"line {getattr(node, 'lineno', '?')}: {msg}")

    def visit_Import(self, node: ast.Import) -> None:
        for a in node.names:
            if not _module_allowed(a.name, self.package):
                self._bad(node, f"import {a.name} is not allowed")

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level > 1:
            self._bad(node, "relative imports may not leave the strategy package")
        elif node.level == 0 and not _module_allowed(node.module or "", self.package):
            self._bad(node, f"from {node.module} import is not allowed")

    def visit_Name(self, node: ast.Name) -> None:
        if node.id in FORBIDDEN_NAMES:
            self._bad(node, f"name {node.id!r} is not allowed")

    def visit_Attribute(self, node: ast.Attribute) -> None:
        attr = node.attr
        if attr.startswith("__") and attr.endswith("__"):
            if attr not in ALLOWED_DUNDERS:
                self._bad(node, f"dunder attribute {attr!r} is not allowed")
        elif attr.startswith("_"):
            own = isinstance(node.value, ast.Name) and node.value.id in {"self", "cls"}
            if not own:
                self._bad(node, f"private attribute {attr!r} of another object")
        self.generic_visit(node)

    def visit_Global(self, node: ast.Global) -> None:
        self._bad(node, "global state is not allowed")

    def visit_Nonlocal(self, node: ast.Nonlocal) -> None:
        self._bad(node, "nonlocal state is not allowed")

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._bad(node, "async code is not allowed")


def check_purity_source(source: str, package: str | None = None,
                        filename: str = "<strategy>") -> list[str]:
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        return [f"syntax error: {exc}"]
    v = _PurityVisitor(package)
    v.visit(tree)
    return [f"{filename}: {p}" for p in v.problems]


def check_purity(package_dir: Path, package: str) -> CheckResult:
    """Every ``.py`` file in the strategy package passes the static rules."""
    problems: list[str] = []
    files = sorted(package_dir.rglob("*.py"))
    if not files:
        return CheckResult("purity", False, f"no Python files in {package_dir}")
    for f in files:
        problems += check_purity_source(f.read_text(), package, str(f.name))
    return CheckResult("purity", not problems, "; ".join(problems[:20]))


# ── 2/3/5. simulator-backed checks ────────────────────────────────────────────

class _Recorder:
    """Wraps a strategy; records every decision (JSON) and how long ``decide`` took."""

    def __init__(self, inner: Strategy) -> None:
        self.inner = inner
        self.manifest = inner.manifest
        self.log: list[tuple[date, dict[str, Any]]] = []
        self.seconds = 0.0

    def decide(self, view: MarketView, book: BookView) -> Decisions:
        t0 = time.perf_counter()
        d = self.inner.decide(view, book)
        self.seconds += time.perf_counter() - t0
        self.log.append((view.day, decisions_to_json(d)))
        return d


def _run(factory: Factory, panel: Panel) -> tuple[_Recorder, pd.Series]:
    rec = _Recorder(factory())
    res = simulate(panel, rec, SIM_COSTS, *SIM_WINDOW)
    return rec, res.equity


def check_determinism_and_budget(factory: Factory, panel: Panel) -> list[CheckResult]:
    a, eq_a = _run(factory, panel)
    b, eq_b = _run(factory, panel)
    same = a.log == b.log and eq_a.equals(eq_b)
    first = next((d for (d, x), (_, y) in zip(a.log, b.log, strict=False) if x != y), None)
    acted = sum(1 for _, x in a.log if x != decisions_to_json(Decisions()))
    mean_ms = 1000 * a.seconds / max(len(a.log), 1)
    return [
        CheckResult("determinism", same, "" if same else f"first difference on {first}"),
        CheckResult("exercised", acted > 0,
                    f"{acted} of {len(a.log)} sessions produced decisions"),
        CheckResult("runtime_budget", mean_ms <= MAX_MEAN_DECIDE_MS,
                    f"mean decide {mean_ms:.2f} ms (cap {MAX_MEAN_DECIDE_MS:.0f})"),
    ]


def check_no_lookahead(factory: Factory, panel: Panel,
                       cut_fractions: Sequence[float] = (0.35, 0.6, 0.85)) -> CheckResult:
    base, eq = _run(factory, panel)
    start = int(panel.dates.searchsorted(pd.Timestamp(SIM_WINDOW[0])))
    end = int(panel.dates.searchsorted(pd.Timestamp(SIM_WINDOW[1]), side="right")) - 1
    for i, frac in enumerate(cut_fractions):
        cut = start + int((end - start) * frac)
        cut_day = panel.dates[cut].date()
        probe, eq2 = _run(factory, perturb_after(panel, cut, seed=100 + i))
        past_a = [x for x in base.log if x[0] <= cut_day]
        past_b = [x for x in probe.log if x[0] <= cut_day]
        if past_a != past_b:
            bad = next((d for (d, x), (_, y) in zip(past_a, past_b, strict=False) if x != y),
                       cut_day)
            return CheckResult("no_lookahead", False,
                               f"decision on {bad} changed when bars after {cut_day} changed")
        upto = eq.index <= panel.dates[cut]
        if not eq[upto].equals(eq2[upto]):
            return CheckResult("no_lookahead", False, f"equity before {cut_day} changed")
    return CheckResult("no_lookahead", True, f"{len(cut_fractions)} cut points")


def check_digest_stable(factory: Factory) -> CheckResult:
    a, b = factory().manifest.digest(), factory().manifest.digest()
    return CheckResult("digest_stable", a == b, f"{a} vs {b}")


# ── 4. test vectors ───────────────────────────────────────────────────────────

def expand_series(spec: object) -> list[float]:
    if isinstance(spec, list):
        return [float(x) for x in spec]
    if not isinstance(spec, Mapping):
        raise ValueError(f"bad series {spec!r}")
    out: list[float]
    if "linear" in spec:
        s, step, n = spec["linear"]
        out = [float(s) + float(step) * i for i in range(int(n))]
    elif "geometric" in spec:
        s, rate, n = spec["geometric"]
        out = [float(s) * (1 + float(rate)) ** i for i in range(int(n))]
    else:
        raise ValueError(f"series needs 'linear' or 'geometric': {spec!r}")
    return out + [float(x) for x in spec.get("then", [])]


class _VectorView:
    """A MarketView over explicit close series; bars are flat (open=high=low=close)."""

    def __init__(self, day: date, sessions: list[date], series: dict[str, list[float]],
                 stocks: set[str]) -> None:
        self._day, self._series, self._stocks = day, series, stocks
        self._calendar = Calendar(sessions)

    @property
    def day(self) -> date:
        return self._day

    @property
    def calendar(self) -> Calendar:
        return self._calendar

    def bars(self, symbol: str) -> Bars | None:
        c = self._series.get(symbol)
        if not c:
            return None
        return Bars(open=c, high=c, low=c, close=c, volume=[5e6] * len(c), raw_close=c[-1])

    def stock_universe(self) -> Sequence[str]:
        return sorted(self._stocks)

    def history_length(self, symbol: str) -> int:
        return len(self._series.get(symbol, []))

    def closes(self, symbol: str) -> Sequence[float]:
        return list(self._series.get(symbol, []))

    def sessions_until_split(self, symbol: str) -> int | None:
        return None


def _compare(expect: Mapping[str, Any], d: Decisions) -> list[str]:
    problems = []
    if expect.get("no_decision") and d != Decisions():
        problems.append(f"expected no decision, got {decisions_to_json(d)}")
    if "rebalance" in expect:
        got = dict(d.rebalance.weights) if d.rebalance else None
        want = {str(k): float(v) for k, v in expect["rebalance"].items()}
        if got is None or set(got) != set(want) or any(
                abs(got[k] - want[k]) > 1e-9 for k in want):
            problems.append(f"rebalance {got} != {want}")
    if "enter" in expect:
        got_e = [e.symbol for e in d.entries]
        if got_e != list(expect["enter"]):
            problems.append(f"enter {got_e} != {expect['enter']}")
    if "exit" in expect:
        got_x = sorted(e.symbol for e in d.exits)
        if got_x != sorted(expect["exit"]):
            problems.append(f"exit {got_x} != {sorted(expect['exit'])}")
    return problems


def run_vector(strategy: Strategy, v: Mapping[str, Any]) -> list[str]:
    day = date.fromisoformat(v["day"])
    series = {s: expand_series(x) for s, x in v.get("instruments", {}).items()}
    stocks = {s: expand_series(x) for s, x in v.get("stocks", {}).items()}
    series.update(stocks)
    n = max((len(x) for x in series.values()), default=1)
    past = [d.date() for d in pd.bdate_range(end=day, periods=n)]
    if past[-1] != day:
        return [f"{day} is not a weekday"]
    future = [d.date() for d in pd.bdate_range(start=day, periods=41)][1:]
    cash = Decimal(str(v.get("cash", 25000)))
    book = BookView(day=day, cash=cash, equity=cash, peak=cash, holdings={})
    view = _VectorView(day, past + future, series, set(stocks))
    return _compare(v.get("expect", {}), strategy.decide(view, book))


def check_test_vectors(factory: Factory, vectors: Mapping[str, Any] | None) -> CheckResult:
    items = list((vectors or {}).get("vectors", []))
    if not items:
        return CheckResult("test_vectors", True, "no vectors declared")
    problems = []
    for i, v in enumerate(items):
        try:
            errs = run_vector(factory(), v)
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            errs = [f"error {type(exc).__name__}: {exc}"]
        problems += [f"{v.get('name', i)}: {e}" for e in errs]
    return CheckResult("test_vectors", not problems,
                       "; ".join(problems[:10]) or f"{len(items)} vectors reproduce")


# ── agent PR path rule ─────────────────────────────────────────────────────────

PROTECTED_PACKAGES = frozenset({"alt_swing_01", "d2_balanced_trend"})
_PATTERNS = (re.compile(r"^app/strategies/([a-z][a-z0-9_]*)/.+$"),
             re.compile(r"^tests/strategies/([a-z][a-z0-9_]*)/.+$"))


def strategy_package(files: Sequence[str]) -> tuple[str | None, list[str]]:
    """The single strategy package the files belong to, or problems."""
    if not files:
        return None, ["the PR changes no files"]
    problems, ids = [], set()
    for f in files:
        m = next((p.match(f) for p in _PATTERNS if p.match(f)), None)
        if m is None:
            problems.append(f"{f}: outside app/strategies/<id>/ and tests/strategies/<id>/")
            continue
        ids.add(m.group(1))
    if len(ids) > 1:
        problems.append(f"more than one strategy package: {sorted(ids)}")
    protected = ids & PROTECTED_PACKAGES
    if protected:
        problems.append(f"reference strategies are human-only: {sorted(protected)}")
    return (ids.pop() if len(ids) == 1 and not problems else None), problems


# ── all ───────────────────────────────────────────────────────────────────────

def run_all(factory: Factory, package_dir: Path | None = None, package: str | None = None,
            vectors: Mapping[str, Any] | None = None, seed: int = 0) -> ConformanceReport:
    """Every check. Static purity runs first; nothing executes if it fails."""
    m = factory().manifest
    report = ConformanceReport(m.strategy_id, m.digest())
    if package_dir is not None and package is not None:
        report.checks.append(check_purity(package_dir, package))
        if not report.passed:
            return report
        if vectors is None and (package_dir / "test_vectors.json").exists():
            vectors = json.loads((package_dir / "test_vectors.json").read_text())
    panel = synthetic_panel(m, seed=seed)
    report.checks.append(check_digest_stable(factory))
    report.checks += check_determinism_and_budget(factory, panel)
    report.checks.append(check_no_lookahead(factory, panel))
    report.checks.append(check_test_vectors(factory, vectors))
    return report
