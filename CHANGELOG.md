# Changelog

All notable changes to this project are documented here.

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versioning follows [Semantic Versioning](https://semver.org/).

---

## [Unreleased]

### Added

**alt-ui in the single deploy (2026-12-18)**

- `kube/ui.yaml` + `kube/ui-configmap.yaml`: the alt-ui dashboard runs as a pod (127.0.0.1:3000,
  read-only root fs, non-root), pinned by `ui_image` and provenance-verified
  (rrbanda/alt-ui `build.yml`). Runtime config only: no URL or key is baked into the image.
- `altoguarda-ui-env` (scoped alt-agi `alt-ui` token, reader key, desk assertion key) and
  `DESK_ASSERTION_SECRET` on the api, from the new vault key `vault_desk_assertion_secret`:
  the api's desk endpoints (instruments, watchlists, bars) now work for the UI.

### Removed

**Desk-era schema and dead code (2026-12-18)**

- Migration `0081_drop_desk_tables` drops the 66 desk-era tables (all empty in production)
  and their trigger functions; `app/models/` and `database.Base` are gone, and migrations
  are written by hand (no autogenerate). Schema = the 11 `orb_*` tables.
- Dead code removed after a whole-repo reference check: unused ORBStream helpers, the
  desk-era `alpaca_paper` account readers, `Executor.submit_target` / `TargetIntent`
  (ADR-008), `ORBSessionState.reset`, unused settings / metrics / service helpers, unused
  backtest helpers, and the pre-0068 export fallback. Eight identical reservation-release
  statements share `orb_utilities.release_reservation`.

### Changed

**Order-path refactor, phase 3 (2026-12-18)**

- Regime-playbook timing lives on the session: `alt_orb.SessionRules` (entry cutoff, EOD
  liquidation start, breakeven) is held in `ORBSessionState.rules`, built by
  `alt_orb.session_rules(values)`. `apply_session_playbook` / `session_breakeven_at_r` and
  their module globals are gone; `entry_cutoff_time`, `eod_liquidation_time` and
  `is_entry_eligible` take the rules (base RULE_MANIFEST values by default).
- A lost-ack entry now moves to RECOVERING in memory as well as in the DB, so the
  RECOVERING watchdog releases an entry that never reached the broker instead of it
  holding a slot and reservation all session.
- Order path decomposed with no behaviour change (pinned by `tests/characterization/`):
  `process_breakout_signal`, `reconcile_position`, `_periodic_reconciliation`,
  `_accumulate_fill_data`, `_restore_session_state_from_db`, `run_session`,
  `_session_or_collection_branch`, `_emergency_close`, `_place_or_restore_stop`,
  `intraday_sweep`, `fetch_or_baseline`, EOD helpers. Entry sizing moved to `app/orb_sizing.py`
  (re-exported from `orb_entry`). Backtest hotspots split with byte-identical outputs
  (engine digest changes once).
- Standards: no `noqa: C901` left; the mypy debt list is empty (all of `app/` strict);
  ruff `BLE001` enforced on `app/` and `backtest/` — every broad except narrows, re-raises,
  logs a traceback, or states its fail-open reason.

### Fixed

- Fire-and-forget worker tasks are held by a loop task factory until done (the loop keeps
  only weak references, so a reconcile / recovery task could be garbage-collected).
- F9 restore: one failing RESERVED row no longer aborts the restart; the RECOVERING watchdog
  failure for one position no longer skips the others that cycle; EOD teardown propagates its
  own cancellation.
- Decisions export: the pre-0068 fallback query runs in a savepoint (it could never run after
  the failed first statement on Postgres).
- Failed signal-rejection writes and market-stream handler bugs log at WARNING (were DEBUG);
  an invalid `sector_sma_period_days` logs instead of being ignored.
- `download_opening5` no longer marks a day complete when a batch failed.

### Removed

**Dead-code removal: unused desk API (2026-12-18)**

- The desk API routers nobody calls are gone from the api process: `accounts`, `orders`
  (`/orders`, `/positions`), `risk`, `ops` (`/diagnostics`, `/reconciliations`,
  `/settlements`), `home` (`/home`, `/activity`, `/session`, `/capabilities`,
  `/events/stream`), `household`, `employer_plans` (`/employer-plans/*`, `/plan-*`),
  `decision_replays`, `chat` (`/threads`), `alerts` (`/alerts`, `/briefings`,
  `/notification-preferences`), `audit_api`, `controls` and `strategies`
  (`/strategies`, `/backtests`, `/research-reports`). These requests now return 404.
- The services and schemas only they used: `account_service`, `paper_sync`, `ops_service`,
  `funding_evidence`, `projection_service`, `desk_commands`, `desk_household`,
  `plan_service`, `wealth_decisions`, `statement_intake`, `book_service`,
  `employer_plan_service`, `audit`, `chat_service`, `alert_service`, `risk_service`,
  `strategy_catalog`, `historical_trials`, `brokers/alpaca_order_terms`,
  `research/decisions`, all of `app/schemas/`, and `auth.require_publisher`.
- Never-imported modules: `brokers/ibkr_gateway.py`, `brokers/fake.py`, `brokers/port.py`,
  `research/orb_replay.py`.
- Still served: `/health`, `/api/v1/health[/ready]`, `/metrics`, `/api/v1/live/*`,
  `/api/v1/intelligence-export/*` and `/api/v1/market/*` (the alt-ui desk proxy uses
  watchlists, instruments and corporate actions). The worker and the reader are unchanged.
- ORM models, migrations and DB tables are untouched. Dropping the orphaned tables will be a
  separate migration after a data check.
- `contracts/openapi.yaml` now describes only `/health` and the `/market/*` reads.
  `tests/surface/test_curl_desk.py` checks those against a real uvicorn process and no
  longer needs a database. `tests/platform/test_private_boundaries.py` checks the desk
  assertion boundaries (foreign scope or subject gives 403, a publisher key gives 401) on the
  market routes and also runs without a database.

### Added

**AI levers: active with a minimum-quantity floor (2026-12-18)**

- Every alt-agi lever is active again (`ALT_AGI_LEVERS_DISABLED=""`, owner decision). This
  supersedes the earlier pause of `doubtful_sizing` and `predicted_return_scaling`.
- New floor (`orb_entry._agi_floor`): an alt-agi cut may shrink an entry down to the
  minimum tradable size, never out of the trade. The doubtful cut, which runs before the
  regime rule, floors at the smallest size that still clears the minimum after the rule.
  Invariant, tested over the 20k-case grid: whenever the no-AI path trades, the AI path
  trades too, at a size between the minimum and the no-AI size. Only the strategy's own
  rules (regime rule, risk cap) reject. `BELOW_MIN_QUANTITY_AFTER_INTEL` no longer occurs,
  and floored steps are marked `floored_at_min=true` in `lever_effects`.
- The backtest's `agi_sizing=max_haircut` corner models the doubtful tier, so experiment
  brackets still cover live sizes.

**Strategy review and adversarial audit (2026-12-18)**

- Strategy decisions:
  - Pause the unvalidated tier cuts `doubtful_sizing` and `predicted_return_scaling`
    (`ALT_AGI_LEVERS_DISABLED`) until the lever registry shows they help. The doubtful
    counterfactual is still recorded.
  - VIX stress is spike-only (VIXY up > 5 %); a falling VIXY no longer halves sizes. This
    applies to live and the backtest mirror.
  - Thin-scan top-up: below `ALTOGUARDA_ORB_MIN_STOCK_UNIVERSE` (20) stocks, the universe is
    filled from the ADV top-30 before the 09:35 RVOL ranking. The ADV list is prefetched
    pre-market, and the step fails open.
- Audit fixes:
  - The catalyst-veto poll now resumes after an F9 restart.
  - The regime playbook is restored from session_stats on F9, including "no playbook".
  - The live playbook validator enforces the catalog bounds (cutoff 30–180, EOD 5–30).
  - A hostile `predicted_return_pct` can no longer raise inside the entry lock.
  - The lever guard never proposes switching off a skip lever.
  - Catalyst-veto reasons are capped.

**Review follow-ups and remaining lever gaps**

- Migration 0080: `orb_signals.lever_effects`. A sizing refusal (`BELOW_MIN_QUANTITY_*`) records the levers evaluated
  up to the step that rejected it, and the SIGNALS export carries it (alt-agi counts entries each lever blocked).
- Lever guard: raises an alt-agi ops alert (`lever_guard_switch_off_proposed`, best effort) when it opens a PR;
  `experiment-promoter` is added to `ALT_AGI_WORKER_ALERT_PRINCIPALS`.
- Runner: a playbook window with no regime session fails as `NO_REGIME_SESSIONS` (alt-agi skips it, no attempt used).
- Regime history: `backtest.cli download-regime` writes SPY/VIXY daily closes to `daily_regime/`. SPY before
  2016-01-04 comes from Yahoo's public chart (split-adjusted close), so the SMA200 bear flag is defined from the
  first backtest day (early-2016 bear sessions were missed). The engine merges it into `_daily_closes`.
- Catalog: a `promoted_playbooks` fidelity gap (playbook params) once `RULE_MANIFEST["regime_playbooks"]` is non-empty.

**Regime playbooks, phase 5 (propose levers through the experiment loop)**

- Engine: `RunConfig.playbook_when` / `playbook_set` apply 1–3 parameters only on sessions where
  `spy_below_sma200` or `vix_stress` held. The point-in-time flags come from `backtest/regime.py`,
  which the runner also uses. `config_hash` is unchanged for configs without a playbook.
- Catalog: a `playbook` block (conditions, the fidelity-ok live-switchable params entry cutoff /
  EOD exit / breakeven, `max_set`). `validate_playbook` and `build_run_config(playbook=...)`.
- Runner: playbook claims (overrides empty) measure **both arms on regime sessions only** (every
  segment and `daily`). Forward compares production without the playbook against production with it.
- Live: `RULE_MANIFEST["regime_playbooks"]` (empty, one line). `active_playbook` /
  `apply_session_playbook` set the session's entry cutoff, EOD start and breakeven, and reset them
  each session. `orb_stops` reads `session_breakeven_at_r()`.
- Promoter: a passing playbook opens a PR adding the condition's entry; a revert removes it (exact inverse).

**AI lever `catalyst_veto`, phase 3 (intraday, skip-only)**

- After the freeze, the worker polls alt-agi `GET /v1/market-data/catalyst-vetoes` for the remaining
  candidates (every `ALT_AGI_CATALYST_VETO_POLL_SECONDS`, default 60). SEC filings since the
  previous close that are negative catalysts (priced or registered offering, PIPE, delisting,
  non-reliance, bankruptcy, late filing) veto the symbol for the session. The entry is refused as
  `CATALYST_VETO:<reasons>` and persisted in `orb_signals.decision`.
- Vetoes are sticky and kept across F9 via `session_stats.catalyst_veto`. Fail-open. Switch off with
  `ALT_AGI_LEVERS_DISABLED=catalyst_veto` or the global kill switch.

**AI lever guard, phase 2 (nightly, never merges)**

- `backtest.cli levers-guard` (nightly step g) reads alt-agi `GET /v1/analytics/levers`. For an
  active alt-agi lever with verdict `HURTS`, it opens a PR adding the lever to
  `ALT_AGI_LEVERS_DISABLED` (`kube/configmap.yaml` + regenerated `generated.yaml`). It is
  idempotent by branch and marker, and a closed PR counts as declined. Rule levers and
  unknown ids are never touched.
- Hermes profile mirror adds `get_lever_registry`.

**AI lever registry, phase 1a (per-lever attribution; migration 0079)**

- `orb_decision_attribution.lever_effects` (JSONB, default `[]`): per entry, each
  post-allocation lever's source (`alt-agi` | `rule`), mode, `applied`, `qty_before`,
  `qty_after`, factor and detail. Exported as `payload.decisions[].lever_effects` in the
  DECISION snapshot (contract 1.1.0, additive).
- The regime haircut is attributed as `market_regime_rule` (SPY<SMA200 / VIX) and
  `regime_sizing` (the extra alt-agi direction/tail haircut over the rule).
- Eligibility vetoes are persisted as `ELIGIBILITY_EXCLUDED:<reasons>`.
- `ALT_AGI_LEVERS_ENABLED` (kill switch, default `true`) and `ALT_AGI_LEVERS_DISABLED`
  (per-lever), read at session start; rule levers are never affected.

### Changed

- **Sizing:** `doubtful_sizing` is active by default (`ALT_AGI_DOUBTFUL_SIZING_ENABLED`
  now `true`): doubtful-tier entries trade 50%. `predicted_return_scaling` is active and
  reduce-only: approved-tier size × `predicted_return_pct / 1.5` clamped to [0.8, 1.0].
  Both only ever reduce size; every other modifier and the final invariant are unchanged.

**Kubernetes deployment (`ansible/deploy-k8s.yml`, `kube/k8s/`)**

- **Generated from one source:** `scripts/gen_k8s.py` converts the Podman pod specs
  into single-replica `Recreate` Deployments and Services. A test fails on drift.
- **Kubernetes-only objects:**
  - the namespace with Pod Security labels;
  - default-deny NetworkPolicies, verified on a real cluster (allowed paths open,
    denied ones refused);
  - backup and retention CronJobs, with a bounded wait for the network policy to
    apply;
  - the orb-worker PodDisruptionBudget;
  - an optional monitoring component (ServiceMonitors, alert rules,
    AlertmanagerConfig).
- **Playbook guarantees, same as Podman:**
  - preflight before any change;
  - pinned digests and signed provenance;
  - credentials from the vault, with a secret-hash annotation so a rotated
    credential rolls exactly the affected pods;
  - apply only when `kubectl diff` reports a change;
  - a pre-change backup job;
  - verified rollouts, images, worker metrics and schema.
- **Hermes:** the agent runs in its own container on both platforms (its own pod /
  Deployment, volume, Service and policies), enforced by tests.
- **Off-host backups:** optional S3 copies (`vault_backup_s3_*`), via a sidecar on
  Podman and the backup job on Kubernetes.


**Deploy — Hermes agent tier pod (alt-agi agent tier ON in every deployment)**

- `kube/hermes.yaml` + `kube/hermes-configmap.yaml`: Hermes gateway (`gateway run`) pinned
  by digest (`-e hermes_image=…@sha256:…`), reachable only on `intelligence-bridge` as
  `http://hermes:8642` (no host port), state on the `hermes-data` volume, exec liveness probe.
- alt-agi configmap enables the tier (`ALT_AGI_AGENT_URL`, `ALT_AGI_MCP_ENABLED`,
  `ALT_AGI_AGENT_PRINCIPALS`, `ALT_AGI_AGENT_REQUIRED`, `ALT_AGI_PIPELINE_ENVIRONMENTS`);
  `ALT_AGI_AGENT_API_KEY` comes from the vault. New vault variables:
  `vault_hermes_api_server_key`, `vault_llm_base_url`, `vault_llm_model`, `vault_llm_api_key`
  (validated in preflight).

### Changed

**Deploy — one idempotent path: `ansible/deploy.yml`**

- `ansible/deploy.yml` converges the stack from pinned GHCR digests and the encrypted
  vault. Re-running with the same inputs reports `changed=0`. Pods are recreated only
  when their rendered manifest, configmap or secrets changed, or they are not running.
- The market-hours guard, pinned-digest, vault-token, image-pull and volume checks run
  before anything changes.
- Pod secrets are rendered in memory and stored with data comparison; no plaintext
  file is written.
- Volume cleanup is limited to dangling anonymous volumes. The old cleanup removed every
  non-data volume on the host, including other projects' volumes.
- `ansible/down.yml` stops the stack and keeps the data volumes.
- The vault is now the single source of credentials. The scoped alt-agi tokens were
  added to it with the same values.
- Removed: `kube/apply.sh`, `ansible/teardown.yml`, `ansible/preflight.yml`,
  `ansible/setup.yml`, `kube/secrets.yaml.example`, the CI deploy workflow
  `.github/workflows/mac-deploy.yml` and its runner doc. CI builds images; an operator
  deploys them.
- Retention and backups now run in a `db-maintenance` pod (`kube/maintenance.yaml`):
  - a nightly verified `pg_dump` to `~/.altoguarda/backups` with 14-day rotation;
  - weekly `orb_archive_old_sessions(90)`.
  The old `CronJob` was never applied: `podman kube play` does not support it, and
  `ignore_errors` hid the failure.
- Production hardening:
  - signed-provenance check of the paper image in preflight;
  - a verified pre-deploy `pg_dump` before any db or api recreate;
  - a gate that the last backup is under 26 hours old;
  - one normalized rendered file per pod, so comment edits and other pods' changes
    don't cause restarts;
  - `podman-restart.service` enabled and a macOS LaunchAgent added, so the stack
    starts after a reboot;
  - a deploy history log for rollback.
- Removed alternative and dead deploy artifacts:
  - `compose.paper.yaml` and `compose.reader.yaml` (second deploy paths);
  - `ops/scripts/export_secrets.sh` (wrote podman secrets to plaintext files);
  - `kube/services-live.yaml` (live execution is permanently disabled);
  - `Containerfile.paper.repack` (unreferenced);
  - the root `archive/` folder of old compose variants.
  `compose.dev.yaml` stays for the disposable test database.
- Deleted the stale plaintext `kube/secrets.yaml` (gitignored, never committed;
  every value is in the vault).

### Removed

**ALT-MOM-01 (inactive momentum strategy)**

- Removed its workers, services, brokers, research modules, scripts, tests and docs,
  plus the code only it reached (pilot, mechanical, SPY smoke, standing grant paths).
- Removed the `/api/v1/trading/*`, `/api/v1/tickets*`, `/api/v1/controls/trading*`,
  `/api/v1/controls/standing-paper*` and `/api/v1/paper-service/*` routes. The reader
  (`app.standing_read_api`) keeps the intelligence export and health routes.
- `ops/portable/runtime.py` keeps only the `api` and `orb-worker` roles.
- Removed the `MOMENTUM_*`, `ALT_MOM_SCAN_ARCHIVE`, standing, validation and pilot
  settings, and the `strategy-worker` compose service.
- No schema change: tables, models and migrations are kept. See `STRATEGIES.md`.

**ALT-MOM-01 database schema (migration `0078_drop_alt_mom_tables`)**

- Drops the 50 tables, 1 view and 17 trigger functions created by the ALT-MOM-era
  migrations 0037-0065 (momentum, standing, paper validation, validation-once, pilot,
  SPY smoke/reprice, mechanical, external actions, `paper_executor_stops`,
  `trading_approval`), the `validation_gate_interlock` trigger on `trading_gates`, and
  the `risk_capture` objects `ops/portable/observer.sql` could install. Explicit,
  ordered drops; no CASCADE. Forward-only: restore from the pre-deploy dump.
- Removes the matching ORM models (`momentum`, `momentum_risk`, `momentum_worker`,
  `native_ledger`, `ranked_opening`, `external_actions`, `TradingApproval`), the
  ALT-MOM grants in `ops/portable/init-db.sql` and `scripts/standing_*_acl.sql`, and
  `ops/portable/observer.sql`, `scripts/validation_once_acl.sql`,
  `scripts/protected_legacy_acl.sql`. `setup_db.py` now expects
  `0078_drop_alt_mom_tables`.

### Added

**Universe — alt-agi eligibility as hard exclusions (`RULE_MANIFEST["eligibility_hard_exclusions"]`)**

- At the 09:25 freeze the worker reads alt-agi's deterministic `EligibilityAssessment` (PUBLIC_OBSERVATION, `__market__`, published 09:15–09:28 ET) via `GET /v1/intelligence` and drops symbols with `eligible=false` for a reason in `ALTOGUARDA_ORB_ELIGIBILITY_HARD_REASONS` (default `HALTED,SPLIT_WITHIN_2_SESSIONS,ILLIQUID`). Re-checked at 09:30 (after the publication deadline): late exclusions are removed before candidates freeze. The full-universe RVOL selection never ranks an excluded symbol, and `orb_risk.check_entry_allowed` refuses entries with `ELIGIBILITY_EXCLUDED`. After the 09:35:30 candidate freeze a background re-check (every 300 s while entries are open) can add entry blocks.
- Selection effect: exclusions are applied *before* the stream cap and, on the full-universe path, before the top-20 RVOL cut, so an excluded name's slot can go to the next-ranked symbol that passes all normal filters (this is not "never adds"). The 09:25 freeze and the 09:30 re-check themselves only remove symbols.
- Lifting: a provably newer record (supersedes the applied one, or a later `recorded_at`) lifts a `HALTED`-only exclusion when the symbol is now eligible or its `halt_status` is `RESUMED_TODAY`. Lifting clears the entry-gate block only — a name already removed from the universe list is not re-added (nor ranked at 09:35:30), and after the candidate freeze only candidates are lifted. `SPLIT_WITHIN_2_SESSIONS` and `ILLIQUID` are sticky for the session. Log `eligibility_lifted symbol=.. reason=ELIGIBLE|HALT_RESUMED`.
- Coverage: alt-agi's `EligibilityAssessment` covers only its premarket-scan symbols. Names from the ADV top-30 fallback and full-universe RVOL names absent from the scan are unassessed and never excluded (fail open); only the entry-time halt checks (`SYMBOL_HALTED`, broker rejections) apply to them.
- Only `model_id="deterministic"`, unexpired, same-session records (`COMPLETE` or `INSUFFICIENT_DATA`) are accepted; anything else — missing, stale, malformed, non-deterministic, fetch error/timeout — fails open (no exclusions, warning, `ELIGIBILITY_<STATUS>` limitation).
- Attribution: `orb_sessions.session_stats.eligibility` (`status`, `intelligence_id`, `recorded_at`, `excluded` {symbol: reasons}, `lifted` {symbol: reason/stage/intelligence_id/previous_reasons}, `limitations`), restored on F9 restart; log `eligibility_excluded symbol=.. reasons=..`. The stats write is bounded to 3 s (`eligibility_stats_persist_timeout`) so it cannot stall the 09:30 OR window.
- `ALTOGUARDA_ORB_ELIGIBILITY_EXCLUSIONS` (default `true`) disables it. The manifest digest changes (new `config_digest`); `VERSION` unchanged. Deploy between sessions only.

### Changed

**Universe — frozen at 09:25 ET from the latest scan; sector cap; published floors**

- The universe is now rebuilt at `RULE_MANIFEST["universe_freeze_et"]` = 09:25 ET from the latest non-superseded alt-agi `/v1/premarket-scan` (alt-agi re-scans 09:15–09:25). The ~08:00 build (scan or ADV) is kept only as the fallback when the 09:25 rebuild is unavailable, empty, raises, or exceeds 120 s. Session/scan rows are persisted after the freeze.
- New `RULE_MANIFEST["max_names_per_sector"]` = 6: at most 6 scan-universe stock slots per TradingView `sector` (shared across gap and ADV slots); rows without `sector` are uncapped.
- Pass-1 scan floors now read the PUBLISHED_RULE manifest values: ADV ≥ `universe_adv_min_shares` (1,000,000; was 300k) and ATR > `universe_atr_min` ($0.50; was $0.10), matching `_filter_assets_by_bars`. Pass 2 also enforces the ADV floor on Alpaca-refined ADV.
- `spy_sma_period` manifest note corrected: SPY<SMA200 feeds the single regime haircut (it is not "logged for context only").

**Exit rule — hold to EOD, 2R profit target removed (ADR-008)**

- `RULE_MANIFEST["profit_target_r"]` (2.0, ALT_ADAPTATION) replaced by `RULE_MANIFEST["exit_rule"] = "stop_or_eod"` (PUBLISHED_RULE). Zarattini, Barbon & Aziz (2024, SSRN 4729284) hold to the close; the strategy has a low win rate and its edge comes from a few large winners that a fixed 2R target truncates. Exits are the protective stop or the 15-minute EOD flatten.
- Entries are now Alpaca **OTO** orders (`order_class=oto`, `stop_loss` only) — the stop stays atomic on fill. `BuyIntent.take_profit_price` removed; `_submit_profit_target` deleted; `_calculate_bracket_pricing` → `_calculate_entry_limit`; `_record_bracket_submission` records only the STOP command. Legacy TARGET cancel/adopt paths kept for pre-change positions.
- Backtest `production()` preset: `profit_target_r=None`.
- The manifest digest changes (new `config_digest` / `candidate_snap_id`); `VERSION` unchanged. Deploy between sessions only.

### Fixed

**Intelligence sizing safety — post-allocation modifiers may only reduce risk**

- **`predicted_return_pct` upsized volatile names by up to +20% risk** (`orb_entry.py`): the approved-tier `clip(pred/1.5, 0.8, 1.2)` scale ran after `orb_portfolio.allocate()`, so a 1.2× scale breached the per-trade risk budget and every other allocation constraint (cash, symbol notional, liquidity, buying power) with no re-cap. alt-agi's value is ATR/or_open × regime × catalyst multipliers — a volatility measure, not a validated return forecast — so it is now a **log-only counterfactual** (`pred_ret_counterfactual_qty`) in both directions.
- **Final per-trade invariant** (`orb_entry.compute_entry_size`): all modifiers now run in one pure function that enforces `final_qty <= alloc.quantity` and `planned_risk <= RISK_PER_TRADE × effective_equity`, clamping and logging `SIZING_INVARIANT_CLAMPED` if ever violated. `planned_risk` is recomputed as exact per-share risk × final shares.
- **Stacked regime haircuts could compound to 1/16** (`orb_entry.py`): SPY<SMA200, VIX stress, alt-agi direction (largely SPY vs SMA50/SMA200 — the same signal) and alt-agi tail risk are now one regime haircut `max(0.5, min(...))` instead of a product.
- **`doubtful` tier 50% reduction is log-only by default**: new `ALT_AGI_DOUBTFUL_SIZING_ENABLED` (default `false`). The counterfactual quantity is persisted to `orb_decision_attribution.shadow_quantity`. Tier computation and attribution are unchanged.
- **Intelligence-derived modifiers leaked into shadow/disabled modes**: alt-agi regime and the deterministic-model 0.85× haircut now apply only when the gate is active (`active_paper`).
- **`ALT_AGI_GATE_THRESHOLD=0.0` was silently coerced to 0.5** (`float(x or 0.5)` in `orb_or_collection.py` and `intelligence_consumer.py`): new `resolve_gate_threshold()` only defaults on missing/blank/invalid values.
- **Tier rule inconsistent with alt-agi**: worker used `rank <= max(1, int(n×t))`; alt-agi publishes `rank/n <= t`. Worker now uses `rank/n <= t` exactly (n=1 → doubtful at t=0.5; ties share a tier); `t <= 0` or `t >= 1` → all approved.
- **Market regime read before it is published**: the worker fetched `MarketRegimeAssessment` pre-market (~08:00–08:55 ET) but alt-agi publishes it at ~09:35 ET (valid 4h), so the multiplier was effectively always 1.0. The regime is now refreshed on every tier fetch (09:35:30, 09:39:30, 10:30, F9 restore); a failed refresh keeps the last applied factors.

**Trading correctness — critical**

- **P&L double-counted on concurrent position close** (`orb_fills.py`): When two `reconcile_position` tasks simultaneously detected `remaining_shares == 0` for the same position, both accumulated `sess.realized_pnl` before either committed the CLOSED state transition. A -$272 trade would appear as -$544, prematurely triggering the daily loss limit. Fixed by making `_process_position_close` return a `bool` (`was_first_close`) and gating P&L accumulation on that value. The check-and-set is atomic at the asyncio cooperative scheduling level (no `await` between `is_terminal()` and `transition()`).

- **403 storm on bracket stop — "held" status not recognized** (`orb_fills.py`): Alpaca bracket order stop legs use `"held"` status before the entry order fills, then transition to `"new"`. The `has_active_stop` check only recognized `"new"`, `"partially_filled"`, `"accepted"`, `"pending_new"`. In the narrow window between entry fill and bracket leg activation, `has_active_stop` evaluated to `False`, causing `_place_or_restore_stop` to submit a redundant stop. Alpaca rejected with HTTP 403, triggering emergency close attempts that also failed — resulting in a storm of 403 errors for the entire session. Fixed by adding `"held"`, `"pending_replace"`, and `"accepted_for_bidding"` to the recognized-active set.

- **`sess.realized_pnl` not restored on F9 container restart** (`orb_restore.py`): After a crash mid-session, `_restore_session_state_from_db` reconstructed `session_stats["gross_pnl"]` from closed positions but left `sess.realized_pnl` at `Decimal("0")`. The daily loss limit uses `realized_pnl` directly — after restart the system acted as if no losses had occurred, allowing further trades beyond the configured limit. For example, after a -$272 loss with a -$500 daily limit, the restart would allow up to -$500 more instead of only -$228. Fixed by computing `realized_pnl` from `gross_pnl` after stats accumulation.

- **RESERVED positions silently skipped at EOD** (`orb_worker.py`): If the process crashed in the ~50ms window between `_insert_entry_to_db` and `executor.submit_entry`, the position remained in `RESERVED` state. `eod_liquidation` handled `SUBMITTED` and filled states but had no branch for `RESERVED`. The entry order may still have been live at the broker with no stop ever placed, and capital was permanently locked in `orb_reservations`. Fixed by adding an explicit `RESERVED` branch that marks the position `CANCELED` and releases the reservation.

- **Capital permanently locked when residual close finds no broker position** (`orb_cleanup.py`): `_close_one_residual_position` marked the position `CLOSED` in `orb_positions` when no broker holding was found, but never updated the corresponding `orb_reservations` row. Capital remained locked indefinitely. Fixed by adding a reservation release to the no-holding path.

**Trading correctness — medium**

- **RESERVED state blocked `session_entries` on intraday F9 restart** (`orb_restore.py`): `_restore_session_state_from_db` added `RESERVED` symbols to `session_entries` (indicating "already attempted this session"). Since RESERVED means the entry never reached the broker, the symbol was incorrectly blocked from re-entry for the rest of the session. Fixed by excluding `RESERVED` from `session_entries` restoration.

- **`_poll_cancel_until_terminal` missing `session=` on `handle_fill` calls** (`orb_entry.py`): For 10-minute retest TTL cancel tasks that fired near session end, if the entry order had actually filled during the TTL window, `handle_fill` fell back to `_sess()` which raises `AssertionError` after session teardown. Filled shares would be left without stop protection. Fixed by threading `session=sess` to both `handle_fill` calls in `_poll_cancel_until_terminal`.

- **`_place_or_restore_stop` fired on positions already flat at broker** (`orb_stops.py`): Added a broker holding check (`get_symbol_holding`) before submitting a new stop. If the broker holds 0 shares — because the bracket stop already closed the position — the function returns early instead of submitting a stop that would generate a 403 error.

- **Breakeven stop replacement left position exposed if resubmit failed** (`orb_stops.py`): `_check_and_move_breakeven` previously cancelled the existing stop first, then submitted the new breakeven stop. If the submission failed (e.g., due to a bracket OCA group constraint), the position was left with no stop protection for the rest of the session. Fixed by reversing the order: submit the new stop first, then cancel the old one only after the new one is confirmed.

**API and infrastructure**

- **Rate limiter bypass after window expiry** (`routers/live.py`): The eviction path deleted the IP bucket key and returned early *without recording the current request's timestamp*. Every subsequent request found an empty bucket and triggered the same early return — bypassing the rate limit permanently after the first window expired. Fixed by recording the timestamp before evicting the bucket.

- **`worker-status` showed Saturday as next market open on Friday evening** (`routers/live.py`): `_phase_and_next` computed the next session open as `now + 1 day`, which is Saturday when called on a Friday evening. Now uses `pandas_market_calendars` (XNYS) to find the actual next trading day, handling weekends and market holidays.

- **Schema version check hardcoded to `0071_orb_executor_grants`** (`ops/portable/setup_db.py`, `kube/apply.sh`): Three new migrations (0072 perf indexes, 0073 heartbeat retention, 0074 data retention) were added after the check was last updated. The init container exited with `UNEXPECTED_SCHEMA`, preventing deployment. Updated to `0074_orb_data_retention`.

- **CI: source-inspection tests broke after module split** (`tests/`): Several tests used `inspect.getsource()` on functions that had moved to new modules (`eod_liquidation`, `_cancel_if_unfilled`, `finalize_candidates`, `_session_id_from`). Updated to import from canonical module locations and to combine source of wrapper + extracted helper.

- **CI: single bracket test failing with DB auth error** (`tests/surface/test_bracket_integration.py`): After the module split, `reconcile_position` calls into `app.orb_fills` and `app.orb_stops`, each with their own `_sessions` import. The test only patched `app.orb_worker._sessions` and `app.orb_monitor._sessions` — the unpatched modules used the real connection string with user `"alt"`, failing auth in CI's `"ci"` user environment. Fixed by adding patches for `app.orb_fills._sessions` and `app.orb_stops._sessions`.

**Concurrency**

- **`_place_or_restore_stop` fired during EOD exit** (`orb_stops.py`): Added `session` parameter so emergency close tasks created by `_place_or_restore_stop` receive the explicit session reference rather than calling `_sess()` after potential session teardown.

- **Attribution tasks not cancelled between sessions** (`orb_entry.py`, `orb_eod.py`, `execution/intents.py`): `_persist_attribution_safe` tasks created by `process_breakout_signal` had no reference stored and were not cancelled in `_session_post_cleanup`. Cross-session DB writes could interleave with the next session's setup. Fixed by adding `attribution_tasks: set[Task]` to `ORBSessionState`, tracking tasks on creation, and cancelling them in `_session_post_cleanup`.

### Changed

**Architecture — ORB module split**

- Decomposed `orb_worker.py` from a single 3,900-line file into 15 focused modules, each with a single clear responsibility. No module exceeds 700 lines; most are under 450.

  | New module | Responsibility |
  |-----------|---------------|
  | `orb_session.py` | Session persistence, universe orchestration, OR collection branch |
  | `orb_scan.py` | Pre-market scan candidates, catalyst-first ranking, ETF floor |
  | `orb_stops.py` | Stop/target submission, emergency close, breakeven |
  | `orb_fills.py` | Fill events, position close, residual cancellation |
  | `orb_signal.py` | Signal validation — preconditions, pricing, quote classification |
  | `orb_persist_entry.py` | Entry DB writes — signals, positions, attributions |

- Eliminated circular import: `_emergency_close` and `_should_move_to_breakeven` moved from `orb_worker.py` to `orb_monitor.py`, their canonical home. Three lazy-import proxy functions removed.

- All ORB functions now accept `session: ORBSessionState | None = None` with `sess = session if session is not None else _sess()` fallback. Functions are unit-testable without global state and do not raise `AssertionError` in background tasks that outlive the session.

**CI improvements**

- mypy coverage expanded from 10 explicit files to `app/orb_*.py` glob — catches type errors in all 6 new modules automatically.
- pip dependency caching added (`actions/cache` keyed on `pyproject.toml` hash) — saves approximately 2 minutes per CI run.
- `container-config` job now declares `needs: test` — the deployment image is never verified against code that failed tests.
- Removed redundant 3-file pre-build test from `build-reader.yml` — `backend-tests.yml` already runs the full test suite on every push.
- `sleep 8/10` replaced with `curl --retry 10 --retry-delay 2 --retry-connrefused` in container health-check steps.
- Coverage enforcement scoped to 15 ORB trading modules — legacy services with no active tests no longer drag the total below the threshold.
- Added `paths-ignore` for `**.md` and `docs/**` — CI is not triggered by documentation-only changes.

**Function decompositions**

- `process_breakout_signal` (304L → 228L): extracted `_compute_entry_allocation` (capital allocation + live guards inside advisory lock) and `_submit_bracket_with_recovery` (order submission + lost-ack recovery).
- `_check_and_move_breakeven` (120L → 74L): extracted `_replace_stop_at_breakeven` (atomic submit-first stop replacement).
- `_update_active_position_quantity` (113L → 39L): extracted `_fix_stop_coverage` (stop-quantity mismatch detection and re-issue).
- `_fix_stop_coverage` (99L → 43L): extracted `_reissue_stop_after_cancel` (persist and submit replacement stop after cancellation confirmed).
- `_cancel_if_unfilled` (119L → 45L): extracted `_poll_cancel_until_terminal` (5-scenario terminal-state polling state machine).
- `_confirm_and_enter` (114L → 86L): extracted `_check_relative_strength` (relative-strength vs SPY validation, fail-open on data errors).
- `_eod_exit_one_position` (138L → 55L): extracted `_resolve_exit_quantity`, `_eod_cancel_target_order`, `_eod_cancel_stop_and_wait`, `_eod_submit_market_exit`.
- `_close_one_residual_position` (126L → 71L): extracted `_cancel_residual_stop_and_target` and `_submit_residual_exit`.

### Added

- `CLAUDE.md` — AI coding agent orientation: module map, session state machine, mock patterns, invariants.
- `CONTRIBUTING.md` — Contributor guide: setup, test tiers, code standards, migration workflow, PR requirements.
- `SECURITY.md` — Security policy: live execution block, secret management, credential rotation, API auth, rate limiting, responsible disclosure.
- `docs/testing-guide.md` — Definitive testing guide: two-tier architecture, conftest fixtures, mock patterns, 7-step E2E test explanation, source-inspection test maintenance.
- `docs/module-map.md` — 15-module ORB architecture: responsibility table, dependency hierarchy, trading phase ownership.
- `docs/architecture.md` — Session lifecycle state machine, dual state model, asyncio concurrency model.
- `docs/data-model.md` — 10 ORB tables, FK relationships, `ORBPositionState` state machine, column semantics.
- `docs/runbook.md` — Day-to-day operations: healthy log patterns, F9 restart procedure, orphan position handling.
- `docs/GLOSSARY.md` — Domain terms: OR, RVOL, ATR14, candidate, signal, position, command, reservation, bracket order, intel tier.
- `docs/adr/ADR-005-module-split.md` — Why and how `orb_worker.py` was split into 15 modules.
- `docs/adr/ADR-006-bracket-stop-held-status.md` — The 403 storm root cause and "held" status fix rationale.
- `docs/adr/ADR-007-pnl-concurrency.md` — `was_first_close` pattern and asyncio atomicity guarantee.
- `INSTALLATION_ID` validator: raises `ValueError` at startup if `ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED=true` and `INSTALLATION_ID` is empty, preventing session ID collisions between deployments.
- `int(round(pnl * 100))` throughout: replaced `int(pnl * 100)` (truncates sub-cent P&L on fractional shares) with banker's rounding.
- 6 new tests for `_check_and_move_breakeven` (3 cases) and `_reconcile_broker_state` (3 cases).

---

## [0.1.0] — 2026-11-28

Initial implementation of the ALT-ORB-01 autonomous paper trading backend.

### Added

- **ALT-ORB-01 strategy** adapted from Zarattini, Barbon and Aziz (2024). Long-only, US equities, 5-minute opening range, top-20 by RVOL, 0.25% risk per trade, ATR-based stops, EOD liquidation.
- **`orb_worker.py`** — Full session orchestrator: pre-market scan, OR collection, candidate ranking, entry window, EOD liquidation, post-close reconciliation.
- **`AlpacaExecutor`** (`app/execution/alpaca.py`) — All Alpaca HTTP calls isolated here. Bracket order submission (entry + stop + target in one OCA group). WebSocket trade-update stream.
- **`SimulatedExecutor`** (`app/execution/simulated.py`) — Deterministic test execution without broker connectivity.
- **`ORBSessionState`** dataclass replacing 18 module-level globals with an explicit typed container.
- **9-step F3 fix**: signal → position → reservation → command insert order enforced to satisfy FK constraints.
- **F9 restart recovery**: on container restart, existing frozen session restored from DB; IEX stream recreated; bracket stops re-verified with broker.
- **FastAPI REST API** (`app/routers/live.py`): live positions, account summary, worker-status, SSE push stream.
- **Intelligence integration** with alt-agi: shadow and active_paper modes, candidate gate, attribution recording in `orb_decision_attribution`.
- **PostgreSQL schema** (migrations 0001–0071): orb_sessions, orb_universe, orb_opening_ranges, orb_signals, orb_positions, orb_reservations, orb_commands, orb_decision_attribution, orb_premarket_scans, orb_volume_baseline.
- **GitHub Actions CI**: unit tests with PostgreSQL service container, paper image build verification, reader image publish, paper release signer with provenance attestation.
- **`compose.paper.yaml`**, **`compose.dev.yaml`**, **`compose.reader.yaml`** — Canonical compose files.
- **`kube/apply.sh`** — Full deployment script using `podman kube play` manifests.
- **4 Architecture Decision Records**: bracket orders (ADR-001), wall-clock sleep (ADR-002), RVOL rank selection (ADR-003), IBKR integration path (ADR-004).

---

[Unreleased]: https://github.com/rrbanda/alt-backend/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/rrbanda/alt-backend/releases/tag/v0.1.0
