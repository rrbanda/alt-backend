# ADR-010: Strategy SDK and sandboxed trials (execution side of the Strategy Lab)

**Status:** Accepted (owner delegated the decision, 2026-12-23)
**Date:** 2026-12-23
**Related:**
- alt-agi `docs/concepts/strategy-lab.md` (design) and spec 0015 (P1, draft);
- ADR-009 (coexistence);
- `docs/specs/ALT-SWING-01.md`;
- alt-data F-0009.

## Context

The owner wants strategies created from plain-English ideas in Mattermost. alt-agi handles the
conversation, research and codegen; **all code runs here.** Today:

- **Three different shapes.** Each strategy is shaped differently, and the `Executor` protocol is the
  only shared interface:
  - ALT-ORB-01: 20 modules, intraday, frozen (F-0007);
  - D2: a pure rule + its own runner;
  - ALT-SWING-01: a pure core + its own simulator.
- **One strategy has the right split.** ALT-SWING-01's research code proved it: a pure rule core (no
  I/O, a manifest digest) driven by one simulator, with a no-look-ahead property test and a
  survivorship-clean panel. It failed on merit, not on tooling.
- **Generated code must be safe to run.** Code written by a coding agent has to be safe *even when it
  is wrong*.

## Decision

### 1. The SDK: strategies only decide

Package `app/strategy_sdk/`. A strategy is a class that **decides**; the framework **acts**.

```python
class Strategy(Protocol):
    manifest: StrategyManifest            # id, version, cadence, params (frozen), digest()
    def review_days(self, calendar: Sessions) -> set[date]: ...   # e.g. weekly, month-end
    def decide(self, view: MarketView, book: BookView) -> Decisions: ...
```

- **`MarketView`** is read-only and truncated at day D *by construction*: a strategy can't ask for
  tomorrow. It offers:
  - bars and history per symbol;
  - the liquid-universe candidates;
  - benchmark series;
  - corporate events ahead.
- **`BookView`:** positions (fill, stop, entry day), cash, equity, peak.
- **`Decisions`** come in two kinds, which cover every daily strategy here:
  - **orders:** `Enter(symbol, shares | risk_frac, limit, stop_rule)`, `Exit(symbol, reason)`,
    `RaiseStop(symbol, price)`;
  - **target weights:** `Rebalance({symbol: weight}, order_type="moc")`, for allocators like D2.
- **Primitives** are shared, reviewed and tested: indicators, ranking, sizing helpers and regime checks.
  They come from `app/swing/{indicators,signals,sizing,exits}.py`, which move into the SDK. Generated
  code must reuse them rather than re-derive them.

### 2. The framework: written once, by people

- **Daily simulator.** It generalizes `backtest/swing/simulator.py`:
  - fills: limit-on-open, MOC, stops with the open resolved first;
  - costs, BIL cash parking, dividends, delisting exits, the drawdown series;
  - the same panel (survivorship v4).
- **Trial runner.** It generalizes `scripts/swing_trial.py`:
  - a pass rule from **fixed pre-registration templates**, whose global floors can't be relaxed
    (deflated Sharpe with the global trial count, BIL margin, max drawdown, an equal-risk passive
    benchmark, the turnover cap);
  - the holdout opens only after development passes, enforced in code;
  - a trial record is written for alt-data.
- **Later (P5): one strategy host for shadow and paper.** It maps `Decisions` to `Executor` calls and
  keeps a virtual ledger per strategy, with symbol claims, on one paper account. Alpaca allows 3 paper
  accounts per login, so ADR-009's dedicated account per strategy doesn't scale.

### 3. Where generated strategies live, and the gates they pass

- **Location:** `strategies/<id>/` is one package per strategy: `strategy.py`, `spec.json` (the
  approved `StrategySpec`) and `test_vectors.json`. `strategies/registry.py` is an explicit list
  edited by human merge only.
- **The agent's PRs** may touch only `strategies/<id>/**` and its tests. That is a path check in CI
  for `agent-pr` PRs, modelled on alt-agi's scope gate.
- **Conformance kit** (`tests/strategy_conformance/`), run on every strategy:
  1. **Purity:** an AST import allowlist (`app.strategy_sdk`, `math`, `decimal`, `dataclasses`,
     `enum`, `typing`, `statistics`). No I/O, clock, randomness or broker.
  2. **Determinism:** the same inputs give the same `Decisions`.
  3. **No look-ahead:** perturbing every bar after D leaves D's decisions unchanged.
  4. **Spec test vectors:** the example days in the approved spec reproduce exactly.
  5. **Digest stability and the runtime budget.**
  6. mypy strict + ruff, as for all of `app/`.

### 4. Sandboxed execution of candidate code

The trial runner (a host job, pulling jobs from alt-agi like the experiment runner) runs candidate
code only:
- from a pinned commit of the PR;
- after the static gates pass;
- inside a container with `--network=none`, a read-only root, the data mounted read-only, **no
  secrets** and CPU/memory/time caps.

Only merged code can reach the strategy host.

### 5. Migration, proving the SDK before anything is generated

1. **Port ALT-SWING-01.** Its results must match `T-2026-12-23-swing-relative-strength` exactly
   (same engine).
2. **Port D2.** It must reproduce its `T-2026-12-21-goal-portfolios` result within 0.1 CAGR points
   and 0.2 drawdown points. The small gap allowed is for the different engine; costs are 5 bps.
3. **ALT-ORB-01 is not ported:** intraday and frozen. v1 is daily only.

## Consequences

- **Small generated surface.** A strategy is typically 50–200 lines of pure code, so review is
  practical and a wrong strategy fails its backtest instead of mis-trading.
- **Reviewed once, shared by all.** The reviewed framework carries the risk: fills, ledgers,
  restarts. Its tests are the safety case for every strategy.
- **Some strategies won't fit.** Intraday, options and shorting can't be expressed in v1. They come
  back as a new ADR if a passing idea needs them.
- **New contracts:**
  - `contracts/strategy-spec.schema.json`, mirroring alt-agi `StrategySpec`;
  - the lab knowledge catalog publish (alt-data findings, datasets, cost model, global trial count);
  - trial claim/results, the same pattern as experiments.
- **Runtime unchanged.** ORB, D2 and the deploy contract are untouched until P5. `app/swing` moves
  under the SDK with its tests.

## Implementation notes (2026-12-23)

What was built, and where it differs from the text above:

- **Location.** Strategies live in `app/strategies/<package>/`, not a top-level `strategies/`, so
  mypy strict and the coverage run include them. The registry is `app/strategies/registry.py`. A
  generated package defines `build() -> Strategy` in `strategy.py` and ships `test_vectors.json`.
- **§5.1, swing parity: met exactly.** On 12 synthetic scenarios and the real 2017–2023 data, the
  SDK reproduces the research simulator's trades and equity to the cent.
- **§5.2, D2 parity: the decisions match; the CAGR criterion as written is not met.**
  - The SDK reproduces all 120 monthly target weights of `T-2026-12-21-goal-portfolios` (84 in
    2016–23, 36 in 2024–26).
  - CAGR is 6.74% vs 6.79% in development and **6.77% vs 7.18%** in the holdout, so the 0.1-point
    tolerance holds in development but not in the holdout.
  - Cause: the trial engine holds constant weights every day (a free daily rebalance). The SDK
    holds whole shares that drift until the month-end rebalance, as the live account does. With
    drifting holdings, the trial engine itself gives 6.78% and 6.68%, within 0.1 points of the SDK
    in both windows.
  - The criterion is therefore re-read as: identical decisions, and the same engine semantics
    within 0.1 points. The trial's 7.18% holdout figure overstates what an account trading D2
    earns.
  - `tests/strategy_sdk/test_parity_d2.py` pins the SDK's D2 to the live allocator's rule.
- **Conformance kit.** `backtest/strategy_sim/conformance.py`, run on every registered strategy by
  `tests/strategy_conformance/`. Two additions to §3:
  - the purity rule also forbids reflection (`getattr`, dunders) and private attributes of other
    objects, so a strategy can't reach behind `MarketView`;
  - an "exercised" check: a strategy that never decides anything fails.
- **Agent PR gate.** `scripts/strategy_pr_gate.py` and the workflow
  `.github/workflows/strategy-pr-gate.yml` (branches `agent/*` or the label `agent-pr`).
- **Trial runner.** `backtest/strategy_sim/trial.py`.
  - Template `beat-cash-v1` holds the floors of the swing pre-registration.
  - `global_trials` counts every hypothesis arm recorded in alt-data (benchmark arms excluded):
    n = 55 today.
  - At that n, **D2 itself fails** the deflated-Sharpe floor (0.275 < 0.95), although it passes
    every return test in 2017–23 (7.6% CAGR, −10.1% drawdown, Sharpe 1.09). The floor is kept:
    it is the price of running many trials.
- **Sandbox.**
  - In the container: `backtest/strategy_sim/sandbox.py`, entrypoint `scripts/strategy_sandbox.py`.
  - On the host: `backtest/strategy_sim/lab_runner.py` (claim, pinned worktree, static gates
    without importing, podman with `--network=none`, a read-only root, read-only mounts, no
    secrets, `--cap-drop=ALL` and caps, then post the result).
  - The image is `Containerfile.sandbox` and holds dependencies only.
  - ETF-only strategies load `build_instrument_panel`, which gives the same results as the full
    panel (verified on D2 over 2017–2026); the full panel peaks near 11 GB.
  - Verified end to end on an example candidate (SPY 210-day timing): it conformed and then failed
    on the drawdown and deflated-Sharpe tests.
- **Contracts.** `contracts/strategy-spec.schema.json`. The lab knowledge catalog comes from
  `backtest/strategy_sim/lab_knowledge.py`, version = content digest, `PUT /v1/lab/knowledge`.
  The trial claim/results endpoints (`/v1/lab/trials/*`) are alt-agi's to add (Strategy Lab P2/P4).
