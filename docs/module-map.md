# ORB Module Map

The ALT-ORB-01 trading engine is split across **15 focused modules**, each with a single responsibility. This document is the definitive reference for where code lives and why.

---

## Module Responsibilities

| Module | Lines | Responsibility |
|--------|-------|----------------|
| `orb_worker.py` | 776 | **Session orchestrator.** `run_session()` + `main()` + startup. Zero business logic — delegates everything. |
| `orb_session.py` | 1369 | **Session lifecycle.** Universe orchestration, DB persistence, OR collection branch, SPY regime check, eligibility exclusions, intel-tier fast poll, catalyst-veto poll (`refresh_catalyst_vetoes`). |
| `orb_scan.py` | 348 | **Pre-market scan.** Catalyst-first universe from TradingView + alt-agi. Pure functions + bar refinement. |
| `orb_universe.py` | 682 | **ADV universe.** Sector SMA filter, OR baselines, pre-market scan fetch from alt-agi API. |
| `orb_or_collection.py` | 456 | **OR data.** WebSocket + REST OR collection, candidate ranking, intel tier fetch at freeze. |
| `orb_entry.py` | 1347 | **Entry execution engine.** Breakout handler → 60s confirmation → `process_breakout_signal` (orchestrator over pre-lock guards, pricing, the locked reserve transaction, submission) → order submission. |
| `orb_sizing.py` | 483 | **Entry sizing.** `compute_entry_size`: allocation → AI lever chain (doubtful, regime, predicted return, model haircut; reduce-only with the min-quantity floor) → risk-budget cap; `LeverEffect` records. |
| `orb_signal.py` | 314 | **Signal validation.** Pure preconditions, pricing, quote classification, exposure checks. No DB writes. |
| `orb_persist_entry.py` | 385 | **Entry DB writes.** FK-ordered inserts (signal → position → reservation → command), attribution. |
| `orb_stops.py` | 1033 | **Stop protection.** Stop/target submission, emergency close, breakeven management, stop coverage. |
| `orb_fills.py` | 460 | **Fill events.** Fill accumulation, position close, residual cancel, fill/terminal routing. |
| `orb_monitor.py` | 1130 | **Reconciliation.** `reconcile_position` (source of truth), periodic polling, EOD exit helpers. |
| `orb_eod.py` | 636 | **EOD phase.** `_session_eod_phase` orchestrator, `eod_liquidation`, entry cutoff, post-cleanup. |
| `orb_restore.py` | 648 | **F9 restart.** DB → memory restore, broker state reconciliation, IEX stream recreation. |
| `orb_cleanup.py` | 397 | **Prior session cleanup.** Close residual positions from crashed prior sessions at startup. |
| `orb_utilities.py` | 350 | **Pure helpers.** `ET` timezone, `_authorized()`, `_position_id()`, `_et()`, `_wait_until()`, order-status sets, `classify_broker_rejection()`. |
| `orb_risk.py` | 640 | **Risk controls.** Kill switch (`orb_controls`), entry gate (halts, PDT, account blocks, position cap, `ELIGIBILITY_EXCLUDED` / `CATALYST_VETO` refusals), loss-limit monitor incl. unrealized + flatten, halt tracking, intraday broker/DB sweep. |
| `orb_full_universe.py` | 521 | **Full-universe RVOL (opt-in).** `ALTOGUARDA_ORB_FULL_UNIVERSE_RVOL`: rank every eligible symbol by opening-range RVOL at 09:35 (the paper's selection). |
| `orb_event_risk_log.py` | 371 | **Event-risk log (observe-only).** Records alt-agi eligibility / event calendar at 09:25 and 09:35:30; never read by a trading path. |

---

## Import Dependency Graph

No cycles. Reading downward = "imports from".

```
orb_utilities          (no ORB imports — pure helpers)
orb_risk               ← orb_signal, orb_eod, orb_monitor (all lazy); imported by
                         orb_entry, orb_stops, orb_monitor, orb_session, orb_restore, orb_worker
orb_universe           ← orb_utilities
orb_scan               ← orb_utilities, orb_universe (indirectly via caller)
orb_or_collection      ← orb_utilities, orb_universe
orb_signal             ← orb_utilities
orb_persist_entry      ← orb_utilities, orb_signal (re-uses _query_live_exposure)
orb_stops              ← orb_utilities, orb_monitor (lazy, for reconcile_position)
orb_fills              ← orb_utilities, orb_cleanup (_cancel_residual_order)
                         orb_monitor (lazy, for reconcile_position)
orb_monitor            ← orb_stops, orb_fills, orb_cleanup
orb_cleanup            ← orb_utilities (no ORB session deps)
orb_entry              ← orb_signal, orb_persist_entry, orb_monitor, orb_universe, orb_utilities
orb_eod                ← orb_or_collection, orb_utilities
orb_restore            ← orb_entry, orb_monitor, orb_or_collection, orb_universe, orb_utilities
orb_session            ← orb_scan, orb_universe, orb_or_collection, orb_entry (lazy)
                         orb_utilities
orb_worker             ← orb_session, orb_eod, orb_monitor, orb_restore, orb_cleanup
                         orb_utilities
```

> **Lazy imports** (resolved at call time, not module load time) are used in three places
> to break circular references: `orb_stops` and `orb_fills` import `reconcile_position`
> from `orb_monitor` via a lazy forwarder function. `orb_session` imports
> `on_breakout_handler` from `orb_entry` inside `_session_or_collection_branch`.

---

## Session Lifecycle — Module Activity Map

Each trading day flows through these phases. The table shows which modules are active.

```
Time (ET)       Phase               Active modules
─────────────────────────────────────────────────────────────────────
~08:30          PRE-MARKET PREP     orb_worker, orb_cleanup, orb_utilities
                                    orb_session (SPY regime check)

08:30–09:30     UNIVERSE BUILD      orb_session, orb_scan, orb_universe
                                    orb_or_collection (baseline fetch)

09:30–09:35     OR COLLECTION       orb_or_collection, orb_universe
                                    orb_session (persist candidates, intel)

09:35           FREEZE              orb_or_collection (finalize_candidates)
                                    orb_session (snap_id, intel tiers)

09:35–close-30m ENTRY WINDOW        orb_entry (on_breakout_handler loop)
                                    orb_signal (validation)
                                    orb_persist_entry (DB writes)
                                    orb_stops (stop placement)
                                    orb_fills (fill events)
                                    orb_monitor (reconcile, polling)

close-30m       ENTRY CUTOFF        orb_eod (new_entries_open = False)

close-15m       EOD LIQUIDATION     orb_eod, orb_monitor (_eod_exit_one_position)
                                    orb_stops (_emergency_close if needed)

post-close      RECONCILE+CLEANUP   orb_monitor (final reconcile)
                                    orb_eod (_session_post_cleanup)
```

**F9 restart** (process crash → container restart): `orb_restore` runs the entire
restore branch, reconstructing `ORBSessionState` from DB and re-creating the IEX stream
so the session resumes as if it never stopped.

---

## Function-to-Module Routing

### Entry flow

| Function | Module | Note |
|----------|--------|------|
| `on_breakout_handler` | `orb_entry` | IEX WebSocket callback |
| `_check_relative_strength` | `orb_entry` | SPY RS check inside confirmation |
| `_confirm_and_enter` | `orb_entry` | 60-second confirmation wait |
| `_check_entry_preconditions` | `orb_signal` | Pure: timing, price, window |
| `_check_daily_loss_limit` | `orb_signal` | Pure: realized P&L gate |
| `_check_symbol_exclusion` | `orb_signal` | Broker holding check |
| `_query_live_exposure` | `orb_signal` | Live DB exposure query |
| `_fetch_and_classify_quote` | `orb_signal` | Quote + retest classification |
| `_calculate_entry_limit` | `orb_signal` | Pure: submitted entry limit (no target — ADR-008) |
| `process_breakout_signal` | `orb_entry` | Full signal → order pipeline |
| `_compute_entry_allocation` | `orb_entry` | Allocation inside advisory lock |
| `_submit_bracket_with_recovery` | `orb_entry` | Submit + lost-ack recovery |
| `_persist_signal_rejection` | `orb_persist_entry` | Rejected signal audit trail |
| `_persist_attribution_safe` | `orb_persist_entry` | Intel attribution (fire-forget) |
| `_insert_entry_to_db` | `orb_persist_entry` | FK-ordered position inserts |
| `_record_bracket_submission` | `orb_persist_entry` | Store OTO stop leg ID |
| `_cancel_if_unfilled` | `orb_entry` | TTL cancel task; TTL capped at the entry cutoff |
| `_poll_cancel_until_terminal` | `orb_entry` | Poll until cancel confirmed |

### Stop & protection flow

| Function | Module | Note |
|----------|--------|------|
| `_place_or_restore_stop` | `orb_stops` | Stop placement dispatcher |
| `_submit_stop_and_persist` | `orb_stops` | Submit stop + persist command |
| `_fix_stop_coverage` | `orb_stops` | Detect/fix stop quantity mismatch |
| `_reissue_stop_after_cancel` | `orb_stops` | Cancel + reissue cycle |
| `_check_and_move_breakeven` | `orb_stops` | `breakeven_at_r` R profit → move stop to entry (off live: `breakeven_at_r=None`) |
| `_replace_stop_at_breakeven` | `orb_stops` | Atomic stop replacement |
| `_emergency_close` | `orb_stops` | Market exit when stop fails |
| `_should_move_to_breakeven` | `orb_stops` | Pure: R-threshold check (`at_r`) |
| `_update_active_position_quantity` | `orb_stops` | Update qty + stop coverage |

### Fill & reconciliation flow

| Function | Module | Note |
|----------|--------|------|
| `handle_fill` | `orb_fills` | WebSocket fill dispatch |
| `_handle_order_terminal` | `orb_fills` | Canceled/expired/rejected routing |
| `_accumulate_fill_data` | `orb_fills` | Cumulative buy/sell qty from DB |
| `_process_position_close` | `orb_fills` | CLOSED transition + P&L (returns bool) |
| `_cancel_residual_target` | `orb_fills` | Cancel orphan TARGET after close |
| `reconcile_position` | `orb_monitor` | **Single source of truth** for position state |
| `_periodic_reconciliation` | `orb_monitor` | REST polling every 30s |
| `_poll_orders_fallback` | `orb_monitor` | 60s fallback poll |

### EOD & session teardown

| Function | Module | Note |
|----------|--------|------|
| `_session_eod_phase` | `orb_eod` | EOD orchestrator (entry cutoff → cleanup) |
| `eod_liquidation` | `orb_eod` | Cancel entries, exit all positions |
| `_eod_exit_one_position` | `orb_monitor` | 4-step exit (target→stop→verify→exit) |
| `_resolve_exit_quantity` | `orb_monitor` | Best-effort qty from DB/broker/holding |
| `_eod_cancel_target_order` | `orb_monitor` | Cancel TARGET before stop |
| `_eod_cancel_stop_and_wait` | `orb_monitor` | Cancel stop, poll terminal |
| `_eod_submit_market_exit` | `orb_monitor` | Idempotent market EXIT command |
| `_session_post_cleanup` | `orb_eod` | Cancel pending tasks, persist stats |

### Session setup & restart

| Function | Module | Note |
|----------|--------|------|
| `run_session` | `orb_worker` | Top-level session orchestrator |
| `_build_fresh_universe` | `orb_session` | Scan or ADV universe → persist |
| `_persist_session_and_scan` | `orb_session` | Write session + scan rows to DB |
| `persist_session` | `orb_session` | Write orb_sessions + orb_universe |
| `_session_or_collection_branch` | `orb_session` | OR collection + candidate freeze |
| `_check_spy_regime` | `orb_session` | SPY SMA200 context (observability) |
| `_session_restore_branch` | `orb_restore` | F9 restart path |
| `_restore_session_state_from_db` | `orb_restore` | Rebuild ORBSessionState from DB |
| `_reconcile_broker_state` | `orb_restore` | Sync broker fills after restart |
| `_close_prior_session_residuals` | `orb_cleanup` | Close orphans from prior sessions |
| `build_universe_from_premarket_scan` | `orb_scan` | TradingView → ranked candidates |
| `_add_etf_floor_to_universe` | `orb_scan` | Append SPY/QQQ ETF floor |
| `build_universe` | `orb_universe` | ADV top-30 fallback universe |
| `fetch_sector_sma_state` | `orb_universe` | Sector ETF SMA filter |
| `finalize_candidates` | `orb_or_collection` | Rank by RVOL, write to DB |
| `_fetch_intel_tiers_at_freeze` | `orb_or_collection` | Alt-agi tier fetch at 9:35 |

---

## Quick Reference — "Where does X live?"

```
I need to change how stops are placed          → orb_stops.py
I need to change fill event handling           → orb_fills.py
I need to change position reconciliation       → orb_monitor.py
I need to change entry order submission        → orb_entry.py
I need to change signal validation logic       → orb_signal.py
I need to change entry DB writes               → orb_persist_entry.py
I need to change EOD liquidation               → orb_eod.py
I need to change the F9 restart path           → orb_restore.py
I need to change the OR collection logic       → orb_or_collection.py
I need to change the pre-market scan           → orb_scan.py
I need to change the ADV universe build        → orb_universe.py
I need to change session persistence           → orb_session.py
I need to change the main session loop         → orb_worker.py
I need to change prior session cleanup         → orb_cleanup.py
I need to change shared timing helpers         → orb_utilities.py
I need to change an AI lever (sizing)          → orb_sizing.py compute_entry_size (+ orb_utilities AGI_LEVERS)
I need to change the catalyst-veto poll        → orb_session.py refresh_catalyst_vetoes / orb_risk.py
I need to change regime-playbook application   → research/alt_orb.py session_rules / SessionRules (+ orb_worker.py, orb_restore.py)
I need to change full-universe RVOL selection  → orb_full_universe.py
```

---

## Module File Headers (at a glance)

Each module's docstring states its responsibility. If you're unsure where to add code,
read the docstring — if it doesn't fit the stated responsibility, it belongs elsewhere.

```python
# orb_worker.py     — session orchestrator, run_session(), main()
# orb_session.py    — session persistence, universe orchestration, OR branch
# orb_scan.py       — pre-market scan, catalyst-first universe, ETF floor
# orb_universe.py   — ADV universe, sector SMA, OR baselines
# orb_or_collection — OR collection, candidate ranking, intel tier fetch
# orb_entry.py      — breakout handler, signal processing, order submission
# orb_sizing.py     — compute_entry_size: AI lever chain (reduce-only), risk-budget cap
# orb_signal.py     — validation, pricing, quote classification (read-only)
# orb_persist_entry — entry DB writes, attribution (FK-ordered inserts)
# orb_stops.py      — stop placement, emergency close, breakeven
# orb_fills.py      — fill events, position close, residual cancel
# orb_monitor.py    — reconcile_position, periodic polling, EOD exit
# orb_eod.py        — EOD phase, entry cutoff, session teardown
# orb_restore.py    — F9 restart, DB→memory restore, broker reconcile
# orb_cleanup.py    — prior session residuals (runs once at startup)
# orb_utilities.py  — pure stateless helpers (ET, authorized, position_id)
```

---

## Tests by module

```
tests/surface/test_orb_worker.py         — run_session, session ID, restart
tests/surface/test_orb_e2e.py            — 7-step sequential E2E (needs DB)
tests/surface/test_module_helpers.py     — _should_move_to_breakeven, handle_fill, etc.
tests/surface/test_new_helpers.py        — preconditions, pricing, exclusion
tests/surface/test_critical_paths.py     — scan filters, ranking, pricing
tests/surface/test_reconcile_eod.py      — reconcile guards, EOD liquidation
tests/surface/test_bracket_integration   — bracket invariant (needs DB)
tests/surface/test_orb_acceptance.py     — strategy acceptance (needs DB)
tests/research/test_alt_orb.py           — pure signal math
tests/research/test_premarket_universe.py — scan candidate functions
```

The conftest `engine` fixture creates an isolated temp database and runs all migrations.
Tests marked with `db` require `TEST_DATABASE_URL` to be set; they are skipped locally
when no DB is available and run in CI against the PostgreSQL service container.
