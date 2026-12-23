# CLAUDE.md — Altoguarda Backend

This file is read by AI coding agents before touching any code. Read it fully before making changes.

---

## What this repo does

Autonomous paper trading backend for the **ALT-ORB-01** opening range breakout strategy. Runs every US market day without human intervention. Executes only on Alpaca Paper (simulated) accounts. **Live execution is permanently disabled** — `ALTOGUARDA_LIVE_EXECUTION_ENABLED=true` raises `ValueError` at startup and cannot be overridden.

---

## Critical invariants — never break these

| Invariant | Location |
|-----------|----------|
| FK insert order: signal → position → reservation → command | `orb_persist_entry._insert_entry_to_db` |
| Advisory lock per session before inserting a position | `orb_entry.process_breakout_signal` |
| `was_first_close` guards P&L accumulation against concurrent closes | `orb_monitor.reconcile_position` |
| `"held"`, `"pending_replace"` in `has_active_stop` status set | `orb_fills._accumulate_fill_data:115` |
| All ORB functions accept `session: ORBSessionState \| None = None` | every `app/orb_*.py` |
| alt-agi levers only **reduce** size or **skip**; never add risk, never touch stops / exits / open positions | `orb_sizing.compute_entry_size`, `orb_risk.check_entry_allowed` |
| Every alt-agi input fails open (unavailable → trade on the strategy's own rules) | `services/intelligence_consumer.py`, `orb_session.refresh_catalyst_vetoes` |
| `setup_db.py` expected schema version must match alembic head | `ops/portable/setup_db.py:126` |

---

## Strategy freeze (alt-data F-0007)

ALT-ORB-01's rules are **frozen** (worker config_digest 229f56c4, 2026-12-19): it runs as a
measurement instrument because it has no net edge after costs (alt-data F-0001). Do not
change `RULE_MANIFEST` strategy rules before the review (200 closed trades or 2027-03-31).
Measurement, safety and infrastructure fixes are allowed. New strategy ideas go through the
backtest and alt-data trials, not into the live rules.

Every backtest run writes `fidelity.json` (`backtest/fidelity.py`). A run whose report has
`"passed": false` is invalid, and the experiment runner refuses to post it.

---

## Strategies

**ALT-ORB-01**: `app/orb_*.py` — 20 modules. Deployed from the private deploy repo rrbanda/alt-infra (`ansible/deploy.yml` there).

ALT-MOM-01 was removed on 2026-12-17; migration `0078_drop_alt_mom_tables` dropped its tables and ORM models. The desk-era tables went in `0081_drop_desk_tables` (2026-12-18); the schema is now the 12 `orb_*` tables (`orb_control_events` added in 0082) plus the 4 `alloc_*` tables of the monthly ETF allocator (0083). See `STRATEGIES.md`.

---

## Module map (20 ORB modules)

| Module | Responsibility | Phase |
|--------|---------------|-------|
| `orb_worker.py` | Session orchestrator — `run_session()`, `main()` | All |
| `orb_session.py` | Session persistence, universe orchestration, OR collection branch, eligibility exclusions, intel-tier fast poll, catalyst-veto poll | Pre-market, OR, entry window |
| `orb_scan.py` | Pre-market scan universe, catalyst ranking, ETF floor | Pre-market |
| `orb_or_collection.py` | OR data collection, candidate freeze, intel tiers | 9:30–9:35 |
| `orb_universe.py` | ADV-based universe, sector SMA filter, OR baseline | Pre-market |
| `orb_entry.py` | Breakout handler, `process_breakout_signal` (orchestrator over small helpers), `_cancel_if_unfilled` | Entry window |
| `orb_sizing.py` | `compute_entry_size`: the AI lever chain (reduce-only, min-quantity floor), `LeverEffect`, `EntrySizing` | Entry window |
| `orb_signal.py` | Signal validation, entry-limit pricing, preconditions, RS check | Entry window |
| `orb_persist_entry.py` | Entry DB writes, attribution, bracket submission records | Entry window |
| `orb_stops.py` | Stop submission (OTO stop leg; no profit target, ADR-008), emergency close, breakeven management | Post-fill |
| `orb_fills.py` | Fill event handling, position close, residual cancellation | Real-time |
| `orb_monitor.py` | `reconcile_position`, periodic polling, EOD exit helpers | Continuous |
| `orb_eod.py` | EOD phase, `eod_liquidation`, EOD exit steps | Close-15min |
| `orb_restore.py` | F9 restart path — restore session from DB | Startup |
| `orb_cleanup.py` | Prior-session residuals, orphan close | Startup |
| `orb_utilities.py` | ET timezone, `_et()`, `_wait_until()`, `_authorized()`, order-status sets, broker rejection classifier | Shared |
| `orb_risk.py` | Kill switch, entry gate (incl. `ELIGIBILITY_EXCLUDED` / `CATALYST_VETO` refusals), loss-limit flatten, halts, intraday sweep | Entry window, continuous |
| `orb_full_universe.py` | Opt-in full-universe RVOL selection (`ALTOGUARDA_ORB_FULL_UNIVERSE_RVOL`) | Pre-market, 9:35 |
| `orb_event_risk_log.py` | Observe-only premarket eligibility / event-calendar recording | Pre-market, 9:35 |
| `orb_control.py` | Owner controls: pause / resume / kill on `orb_controls`, every request audited in `orb_control_events`; `go_live` always refused. CLI run by alt-infra's gated executor (`python -m app.orb_control`) | Any time |

Full import DAG: see `docs/module-map.md`. Diagram: `diagrams/orb-module-dependencies.png`.

---

## Session parameter threading — required pattern

Every ORB function must follow this pattern:

```python
async def my_function(
    ...,
    session: ORBSessionState | None = None,
) -> None:
    sess = session if session is not None else _sess()
    # use sess.xxx — never _sess() directly in the body
```

**Why:** Enables unit testing without module-level global state. `_sess()` raises `AssertionError` outside `run_session()`. Without explicit `session=`, fire-and-forget tasks created after session teardown crash.

**When adding a new function** that takes `session=`, always pass it through to any sub-functions that accept it.

---

## ORBSessionState — the session's in-memory state

Defined in `app/execution/intents.py`. Lives only while `run_session()` executes. Lost on crash — DB is authoritative.

Key fields:

```python
active_positions: dict[str, ORBPosition]   # position_id → ORBPosition
session_entries: set[str]                  # symbols with accepted entries this session
candidates: list[dict]                     # top-20 frozen at 9:35 AM
intel_tier: dict[str, str]                 # symbol → "approved"|"doubtful"|"unranked"
realized_pnl: Decimal                      # cumulative session P&L (daily loss limit)
session_stats: dict[str, Any]             # dashboard counters
intel_refresh_task: Task | None           # background tier refresh
attribution_tasks: set[Task[None]]        # in-flight attribution writes
```

**F9 restart:** `_restore_session_state_from_db()` reconstructs from PostgreSQL. Fields NOT restored from DB default to their zero values — this is intentional for `new_entries_open=True`, `sector_sma_state={}` (fetched fresh).

---

## ORBPositionState machine

```
RESERVED → SUBMITTED → PROTECTED → EXITING → CLOSED
                    ↓              ↓
                CANCELED       RECOVERING
```

Diagram: `diagrams/orb-position-states.png`.

- **RESERVED** — capital locked, entry never reached broker. EOD auto-cancels these.
- **SUBMITTED** — entry order live at Alpaca. TTL cancel scheduled.
- **PROTECTED** — fill confirmed, bracket stop active. `eod_exit_attempted` guards reconcile.
- **RECOVERING** — submission failed or lost-ack. `reconcile_position` will recover via `client_order_id`.
- **EXITING** — EOD market sell submitted.
- **CLOSED** — terminal. `realized_pnl_usd` set, reservation released.

---

## AI levers (alt-agi influence on the order path)

alt-agi never places orders; the worker reads its deterministic outputs and applies them
as named **levers**, each reduce-only or skip-only, recorded per entry, and switchable:

| Lever | Effect | Where |
|---|---|---|
| `doubtful_sizing`, `regime_sizing`, `predicted_return_scaling`, `model_haircut` | shrink the size (never grow) | `orb_sizing.compute_entry_size` → `orb_decision_attribution.lever_effects` |
| `eligibility_exclusion` | skip a symbol alt-agi marks ineligible (pre-freeze + entry gate) | `orb_session`, `orb_risk` |
| `catalyst_veto` | skip a remaining candidate on a negative SEC filing (polled every 60 s after 09:35) | `orb_session.refresh_catalyst_vetoes`, `orb_risk` |

- Switches: `ALT_AGI_LEVERS_ENABLED=false` (all), `ALT_AGI_LEVERS_DISABLED=<ids>` (some), read at session start.
- Records: `orb_decision_attribution.lever_effects` (accepted entries), `orb_signals.lever_effects`
  (sizing refusals, migration 0080), refusal reasons in `orb_signals.decision`.
- Value: alt-agi `GET /v1/analytics/levers`; the nightly lever guard (`backtest/lever_guard.py`)
  opens an issue on rrbanda/alt-infra asking to switch off a lever measured HURTS — it never
  edits that repo.
- **Regime playbooks** (`RULE_MANIFEST["regime_playbooks"]`, empty by default) are *propose*
  levers: only a merged, backtest-validated experiment PR writes one. `alt_orb.session_rules`
  builds the session's entry cutoff / EOD start / breakeven into `ORBSessionState.rules` (never module state).

---

## Running tests

```bash
# Unit tests (no DB, no Alpaca) — fast, run before every commit
python -m pytest -q

# Type check — strict, all of app/ and backtest/ (same as CI); no per-module exemptions.
python -m mypy app/ backtest/

# Lint
python -m ruff check app/ tests/ backtest/ scripts/ ops/
```

Integration tests need `TEST_DATABASE_URL` (see `docs/testing-guide.md`).

---

## Mock pattern for `_sessions`

After the module split, **patch every module** that uses `_sessions` independently:

```python
with patch("app.orb_worker._sessions", factory), \
     patch("app.orb_monitor._sessions", factory), \
     patch("app.orb_fills._sessions", factory), \
     patch("app.orb_stops._sessions", factory):
    await reconcile_position(pid, mock_executor)
```

Patching only `app.orb_worker._sessions` will hit the real DB in other modules and fail with `password authentication failed`.

---

## Adding a migration

1. `alembic revision -m "description"` and write `upgrade()` by hand with `op.execute` / `op.create_table` (there are no ORM models — the ORB worker uses raw SQL — so autogenerate is not used)
2. Add `GRANT INSERT, UPDATE ON new_table TO alt_paper_executor;` in the upgrade function
3. Update `ops/portable/setup_db.py:126` → change expected schema version string; the post-deploy check `ansible/test.yml` in rrbanda/alt-infra pins the same string, so update it there in the deploy that ships this migration
4. Run tests with a live DB to confirm migrations apply cleanly

---

## CI requirements

Every commit must pass:
- `python -m ruff check app/ tests/ backtest/ scripts/ ops/` — zero errors
- `python -m mypy app/ backtest/` — zero errors (strict, no per-module exemptions)
- ruff selects `E, F, I, UP, B, C901, BLE`: complexity ≤ 15 everywhere (no `noqa: C901`);
  in `app/` and `backtest/` a broad `except Exception` must narrow, re-raise, log with
  traceback (`exc_info=True` / `logger.exception`), or carry `# noqa: BLE001 — <reason>`
  for a deliberate fail-open boundary
- `python -m pytest -q` — about 1,800 tests (1,826 with a database, as CI runs them; no
  exclusions); `tests/characterization/` pins the order
  path (`process_breakout_signal`, `reconcile_position`, F9 restore) — change those pins only
  for a deliberate behaviour change

CI also enforces coverage ≥ 60% on `app/` (about 75% today).

---

## Triggering a paper image build

The orb-worker image is **not** built on every push. Trigger explicitly:

```bash
date > .github/paper-release-request
git add .github/paper-release-request
git commit -m "ci: request paper release"
git push
# CI: Request qualified Paper image → ~10 min → pushes to GHCR
```

CI never deploys. This repo builds and signs images only. Deployment and operations live in
the private repo **rrbanda/alt-infra** (`~/alt-infra`, the only place infra lives). That
covers pinning a digest in its `releases/images.yml`, deploying, rolling back, host jobs, the
operator runbook and security operations. Follow its `CLAUDE.md`. Find the latest published
digest with:

```bash
gh api 'users/rrbanda/packages/container/alt-backend-paper/versions?per_page=1' --jq '.[0].name'
```

Nothing deploy-related lives in this repo: no `ansible/`, `kube/`, vault, runbook or host setup,
and no code here knows alt-infra's file layout. Pod settings this code reads (e.g.
`ALT_AGI_LEVERS_DISABLED`) are set by alt-infra; the nightly lever guard only files an issue
there.

---

## Key files

| File | Purpose |
|------|---------|
| `app/execution/intents.py` | ORBSessionState, ORBPosition, all intent dataclasses |
| `app/execution/base.py` | Executor protocol — the broker interface |
| `app/desk_events.py` | Facts-only #desk session events (`ALTOGUARDA_DESK_EVENTS_URL`, schema `contracts/desk-events.schema.json`); fire-and-forget, never blocks trading |
| `app/orb_control.py` | Owner pause / resume / kill (audited in `orb_control_events`); `go_live` always refused |
| `app/allocator/` | Monthly ETF allocator, role `allocator`: D2 balanced trend (`d2.py`, pure rule; alt-data T-2026-12-21-goal-portfolios) and `runner.py` (month-end MOC rebalance, daily ledger with self-credited dividends). Shares ORB's paper account, trades only IVV/IEF/BIL, off unless `ALTOGUARDA_ALLOCATOR_ENABLED=true` |
| `app/execution/alpaca.py` | AlpacaExecutor — ALL Alpaca HTTP calls, only here |
| `app/strategy_sdk/`, `app/strategies/` | Strategy SDK (ADR-010): strategies only `decide()`; `registry.py` is the human-merged list (ALT-SWING-01, D2) |
| `backtest/strategy_sim/` | SDK simulator, conformance kit, pre-registered trial runner (`trial.py`), sandbox entry + host lab runner, lab knowledge catalog (alt-agi Strategy Lab) |
| `contracts/strategy-spec.schema.json` | StrategySpec, mirrored by alt-agi; pass-rule overrides may only tighten |
| `app/swing/`, `backtest/swing/` | ALT-SWING-01 research: a pure rule core plus a daily portfolio simulator on the survivorship-v4 panel. It failed G1 (alt-data F-0009) and becomes the Strategy SDK (ADR-010). Not deployed |
| `app/research/alt_orb.py` | RULE_MANIFEST, signal math, ATR14, RVOL |
| `app/research/orb_portfolio.py` | Position sizing — 6 capital constraints |
| `ops/portable/setup_db.py` | DB migration + role setup (runs in init container) |
| rrbanda/alt-infra | Deploy repo (private): `ansible/deploy.yml`, `kube/`, vault, `releases/images.yml`, `ops/DEPLOYMENT.md` |
| `docs/module-map.md` | Detailed module ownership and routing |
| `docs/architecture.md` | Session lifecycle, concurrency model, state machine |
| `docs/data-model.md` | DB schema, FK ordering, state machine |
| rrbanda/alt-infra `ops/RUNBOOK.md` | Operator runbook — on-call reference (operations live in alt-infra) |

---

## Skill routing

When the user's request matches an available skill, invoke it via the Skill tool.

Key routing rules:
- Product ideas / brainstorming → `/office-hours`
- QA / testing site behavior → `/qa`
- Code review / diff check → `/review`
- Ship / deploy / PR → `/ship`
- Architecture diagrams → `/diagram`
