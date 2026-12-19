# ORB Data Model Reference

This is the authoritative reference for the ALT-ORB-01 database schema. All 10 ORB tables live in the `observer` PostgreSQL database alongside the broader momentum trading tables.

Current schema version: **`0074_orb_data_retention`**

---

## Schema Overview

```
orb_sessions ──┬── orb_universe            (eligible symbols)
               ├── orb_opening_ranges      (frozen 09:30–09:35 OHLCV)
               ├── orb_volume_baseline     (14-session volume history)
               ├── orb_premarket_scans     (raw TradingView scan results)
               ├── orb_signals ────────────── orb_decision_attribution
               │       │
               │       └── orb_positions ──┬── orb_commands
               │                           └── orb_reservations
               └── [session_stats JSONB column]
```

**Key design principles:**
- `orb_sessions.id` is a deterministic SHA-256 of `(date, scope, strategy_version, config_digest)`. Restarting a worker on the same day finds the same session ID — no duplicates.
- `orb_positions.id` is a deterministic SHA-256 of `(session_id, symbol, attempt)`. The `attempt` counter enables re-arm after cancel without collision.
- `orb_commands` is written **before** every broker POST. This provides at-least-once delivery with client-order-id deduplication.
- The advisory lock in `process_breakout_signal` ensures only one entry attempt per session can be in-flight at a time.

---

## Tables

### `orb_sessions`

One row per trading session. Created once at session start; `frozen_at` is set when OR collection completes and candidates are locked.

| Column | Type | Description |
|--------|------|-------------|
| `id` | text PK | SHA-256 of `(session_date, scope, strategy_version, config_digest)` |
| `session` | date | Trading date |
| `strategy_version` | text | e.g. `"ALT-ORB-01.1.0.0"` |
| `config_digest` | text | SHA-256 of `alt_orb.config()` — changes when strategy params change |
| `feed` | text | `"iex"` or `"sip"` |
| `scope` | text | `"paper:{INSTALLATION_ID}"` — isolates multi-deployment data |
| `frozen_at` | timestamptz | Set at 09:35 ET when OR collection completes. NULL = session not yet frozen |
| `universe_count` | int | Number of symbols in the morning universe |
| `candidate_count` | int | Symbols surviving OR → RVOL filtering |
| `session_stats` | jsonb | Heartbeat (60s) + session end: `{attempted, filled, stopped, eod, emergency, target_hit, unknown, losses, consecutive_losses, gross_pnl}`. Exit counters come from the sell order that filled (STOP→stopped, EXIT→eod, EMERGENCY_EXIT→emergency; `target_hit` is legacy TARGET legs only, ADR-008). `losses` = total losing closes (displayed). `consecutive_losses` = current losing streak (+1 per losing close, reset by a winning close, unchanged by 0-P&L/0-share closes; restored from closed positions in `closed_at` order) — input of the LIVE-only circuit breaker. `gross_pnl` is USD |
| `last_active_at` | timestamptz | Heartbeat updated every 60s by orb-worker. Used by the dashboard `worker_alive` flag |
| `created_at` | timestamptz | Row creation time |

**Written by:** `orb_session.persist_session()` at session start  
**Unique constraint:** `(session, scope, strategy_version)` — one active session per day per deployment  
**Indexes:** `ix_orb_sessions_created_at` for data-retention queries

---

### `orb_universe`

The premarket eligible symbol list for a session. Built from ADV top-30 or catalyst-first TradingView scan.

| Column | Type | Description |
|--------|------|-------------|
| `session_id` | text FK | References `orb_sessions.id` |
| `symbol` | text | Ticker |
| `atr14` | numeric | 14-day Average True Range at session start |
| `adv20` | numeric | 20-day average daily dollar volume |
| `prior_close` | numeric | Previous day close |
| `rank` | int | 1-based rank (gap stocks rank higher than ADV stocks) |
| `source` | text | `"scan"` (TradingView), `"adv_fallback"`, or `"etf_floor"` (SPY/QQQ) |

**Written by:** `orb_session.persist_session()` immediately after session row  
**Unique constraint:** `(session_id, symbol)`

---

### `orb_volume_baseline`

14-session opening volume history per symbol × feed. Used to compute RVOL (today's opening volume ÷ 14-session average).

| Column | Type | Description |
|--------|------|-------------|
| `symbol` | text | Ticker |
| `session` | date | Trading date of this observation |
| `feed` | text | `"iex"` or `"sip"` |
| `opening_volume` | bigint | 09:30–09:35 share volume observed on this date |

**Written by:** `orb_universe.fetch_or_baseline()` during pre-market prep  
**Unique constraint:** `(symbol, session, feed)`

---

### `orb_opening_ranges`

The frozen 09:30–09:35 ET opening range for each candidate. Written once at 09:35 ET and never updated.

| Column | Type | Description |
|--------|------|-------------|
| `id` | text PK | SHA-256 of `(session_id, symbol)` |
| `session_id` | text FK | References `orb_sessions.id` |
| `symbol` | text | Ticker |
| `or_open`, `or_high`, `or_low`, `or_close` | numeric | Five-minute candle OHLC |
| `or_volume` | bigint | Five-minute share volume (IEX feed) |
| `liquidity_volume` | bigint, nullable | `or_volume` scaled to full-market volume by the symbol's IEX share; used for the sizing liquidity cap (migration 0077) |
| `rvol` | numeric | Relative volume vs 14-session baseline |
| `rvol_rank` | int | 1-based rank by RVOL descending |
| `is_bullish` | bool | `or_close > or_open` |
| `atr14` | numeric | ATR(14) at session freeze time |
| `entry_limit` | numeric | `or_high + 0.025 × atr14` — the limit price for entry orders |
| `stop_reference` | numeric | `or_high - 0.1 × atr14` — the planned stop distance |

**Written by:** `orb_or_collection.finalize_candidates()` at 09:35 ET  
**Indexes:** `rvol_rank` for candidate selection

---

### `orb_premarket_scans`

Raw TradingView scan results fetched before market open. For pipeline transparency — shows the full 200-symbol starting universe before ATR/ADV/RVOL filtering.

| Column | Type | Description |
|--------|------|-------------|
| `id` | text PK | SHA-256 of `"premarket-scan:{session_id}"` |
| `session_id` | text FK | References `orb_sessions.id` |
| `source` | text | `"tradingview"` |
| `scanned_at` | timestamptz | When the scan was fetched (~8 AM ET) |
| `total_returned` | int | Number of symbols from TradingView (typically 200) |
| `candidates` | jsonb | Full scan payload: `[{symbol, gap_pct, relative_volume, close, atr, avg_volume_10d, ...}]` |

**Written by:** `orb_session._persist_session_and_scan()` during pre-market  
**Index:** `ix_orb_premarket_scans_session_id`

---

### `orb_signals`

Every breakout event detected by the IEX stream, whether accepted or rejected. Provides a complete audit trail of the entry decision process.

| Column | Type | Description |
|--------|------|-------------|
| `id` | text PK | SHA-256 of `(session_date, symbol, trigger_time, or_high, feed)` |
| `session_id` | text FK | References `orb_sessions.id` |
| `symbol` | text | Ticker |
| `signal_type` | text | `"ORB_BREAKOUT"` |
| `or_high` | numeric | The OR high that was crossed |
| `trigger_price` | numeric | Price at which the cross was detected |
| `trigger_time` | timestamptz | When the cross was detected |
| `decision` | text | `"ACCEPTED"` or `"REJECTED"` |
| `rejection_reason` | text | Why rejected: `NO_ENTRY_LIMIT`, `PRICE_EXCEEDS_LIMIT`, `ZERO_QUANTITY:...`, `DAILY_LOSS_LIMIT:...`, `LIVE_GUARD:...`, `CANDLE_CLOSE_REJECTED`, `RELATIVE_WEAKNESS`, etc. |

**Written by:** `orb_persist_entry._persist_signal_rejection()` for rejections; `orb_persist_entry._insert_entry_to_db()` for accepted signals

---

### `orb_positions`

The core position state machine. One row per entry attempt per symbol per session.

| Column | Type | Description |
|--------|------|-------------|
| `id` | text PK | SHA-256 of `(session_id, symbol, attempt)` — deterministic, enables idempotency |
| `session_id` | text FK | References `orb_sessions.id` |
| `signal_id` | text FK | References `orb_signals.id` (nullable — set after signal insert) |
| `state` | text | See state machine below |
| `planned_quantity` | int | Shares calculated at signal time |
| `planned_entry_price` | numeric | OR high + buffer |
| `planned_stop_price` | numeric | Planned stop distance |
| `planned_risk_usd` | numeric | `(entry - stop) × qty` |
| `actual_quantity` | int | Shares actually filled (set on PROTECTED) |
| `actual_avg_entry` | numeric | Volume-weighted average fill price |
| `actual_stop_price` | numeric | Current stop price (updated on breakeven move) |
| `broker_order_id` | text | Alpaca broker ID for the entry order |
| `stop_order_id` | text | Alpaca broker ID for the current active stop |
| `realized_pnl_usd` | numeric | Set on CLOSED: `(avg_exit - avg_entry) × qty` |
| `submitted_at` | timestamptz | When entry was sent to broker |
| `filled_at` | timestamptz | When entry fill was confirmed |
| `protected_at` | timestamptz | When stop was placed |
| `closed_at` | timestamptz | When position closed |

**Indexes:** `(session_id, symbol)`, `state`

---

### `orb_positions` State Machine

```
                  ┌─────────────────────────────────────────────────┐
                  │  process_breakout_signal acquires advisory lock  │
                  └─────────────────┬───────────────────────────────┘
                                    │ _insert_entry_to_db
                                    ▼
                              ┌──────────┐
                              │ RESERVED │  ← allocation held, entry not yet sent
                              └────┬─────┘
                                   │ executor.submit_entry() succeeds
                                   ▼
                              ┌───────────┐
                              │ SUBMITTED │  ← entry order live at Alpaca
                              └────┬──────┘
              cancel TTL fires ───►│◄─── entry filled (handle_fill)
                                   │
              ┌────────────────────┼─────────────────────────────┐
              │                    │                             │
              ▼                    ▼                             ▼
         ┌──────────┐       ┌───────────┐              ┌──────────────┐
         │ CANCELED │       │ PROTECTED │              │  RECOVERING  │
         │ (zero    │       │ (stop live│◄─ retry ─────│ (stop submit │
         │  fill)   │       │  at Alpaca│              │  failed)     │
         └──────────┘       └─────┬─────┘              └──────────────┘
                                  │
                    ┌─────────────┼──────────────────┐
                    │             │                  │
              stop fills    EOD exit          emergency
                    │        submitted            close
                    ▼             ▼                  ▼
               ┌─────────────────────────────────────┐
               │              EXITING                │
               └──────────────────┬──────────────────┘
                                  │ fill confirmed
                                  ▼
                             ┌────────┐
                             │ CLOSED │  ← P&L recorded, reservation released
                             └────────┘

Also terminal: REJECTED (broker-side rejection, treated same as CANCELED)
```

**What changes at each transition:**

| Transition | Trigger | DB changes |
|------------|---------|------------|
| → RESERVED | `_insert_entry_to_db` | Row inserted with state=RESERVED |
| RESERVED → SUBMITTED | `_record_bracket_submission` | `state`, `broker_order_id`, `stop_order_id`, `submitted_at` |
| SUBMITTED → PROTECTED | `handle_fill` | `state`, `actual_quantity`, `actual_avg_entry`, `actual_stop_price`, `filled_at`, `protected_at` |
| SUBMITTED → CANCELED | `_poll_cancel_until_terminal` | `state`, `closed_at`; reservation RELEASED |
| PROTECTED → RECOVERING | `_place_or_restore_stop` failure | `state` |
| RECOVERING → PROTECTED | `reconcile_position` success | `state`, `stop_order_id` |
| PROTECTED → EXITING | `_eod_submit_market_exit` | `state` |
| EXITING → CLOSED | `_process_position_close` | `state`, `realized_pnl_usd`, `closed_at`; reservation RELEASED |
| RESERVED → CANCELED | EOD `eod_liquidation` | `state`; reservation RELEASED |

---

### `orb_reservations`

Atomic hold on cash, risk, and symbol concentration for a position. Prevents over-allocation when multiple signals arrive concurrently. The advisory lock ensures only one reservation is created per position, but multiple positions can hold reservations simultaneously.

| Column | Type | Description |
|--------|------|-------------|
| `id` | text PK | SHA-256 of `"reservation:{position_id}"` |
| `position_id` | text FK | References `orb_positions.id` |
| `cash_hold_usd` | numeric | `planned_quantity × planned_entry_price` |
| `risk_hold_usd` | numeric | `planned_risk_usd` |
| `notional_usd` | numeric | Same as cash_hold_usd |
| `state` | text | `PENDING` → `RELEASED` |
| `released_at` | timestamptz | Set when position closes or cancels |

**Written by:** `orb_persist_entry._insert_entry_to_db()` immediately after position row  
**Released by:** `_process_position_close()` and `_poll_cancel_until_terminal()` on CANCELED

---

### `orb_commands`

The order intent ledger. Every order sent to the broker has a corresponding command row written **before** the broker POST. Provides idempotency (re-send with same `id` = no-op via `ON CONFLICT DO NOTHING`) and the fill accumulation input for `reconcile_position`.

| Column | Type | Description |
|--------|------|-------------|
| `id` | text PK | Deterministic SHA-256 — the `client_order_id` sent to Alpaca |
| `position_id` | text FK | References `orb_positions.id` |
| `command_type` | text | See values below |
| `payload` | jsonb | Order parameters including `broker_order_id` after submission |
| `submitted_at` | timestamptz | When the command was persisted |
| `terminal_state` | text | `"canceled"`, `"filled"`, etc. — written when terminal confirmed |

**command_type values:**

| Value | Meaning | Written by |
|-------|---------|------------|
| `ENTRY` | Entry limit order | `_insert_entry_to_db` |
| `STOP` | Protective stop-market | `_submit_stop_and_persist`, breakeven move |
| `TARGET` | Legacy only — 2R target legs of positions opened before ADR-008; no longer written | (removed `_submit_profit_target`) |
| `EXIT` | Market exit (EOD or emergency) | `_eod_submit_market_exit`, `_submit_residual_exit` |
| `EMERGENCY_EXIT` | Market exit after stop failure | `_emergency_close` |

**How `reconcile_position` uses commands:**

```
For each command row:
  1. GET order state by client_order_id (command.id)
  2. If ENTRY: add filled_qty to cum_buy_qty
  3. If STOP/EXIT/EMERGENCY_EXIT/TARGET: add filled_qty to cum_sell_qty
  4. If STOP is "new"/"held"/"pending_new"/"accepted": mark has_active_stop=True

remaining_shares = cum_buy_qty - cum_sell_qty
→ remaining == 0: close position, record P&L
→ remaining > 0, no active stop: place new stop
→ remaining > 0, active stop: update DB actual_quantity
```

**Index:** `ix_orb_commands_submitted_at` for data retention queries

---

### `orb_decision_attribution`

Intelligence consumption audit trail. One row per accepted signal showing which intelligence tier the symbol was in and how the orb-worker consumed it. Used by alt-agi to evaluate gate quality over time.

| Column | Type | Description |
|--------|------|-------------|
| `id` | text PK | Deterministic SHA-256 |
| `session_id` | text FK | References `orb_sessions.id` |
| `signal_id` | text FK | References `orb_signals.id` |
| `symbol` | text | Ticker |
| `intelligence_tier` | text | `"approved"`, `"doubtful"`, or `"unranked"` at freeze time |
| `consumption_result` | text | `"GATE_APPROVED"`, `"GATE_UNRANKED"`, `"DISABLED"` |
| `baseline_quantity` | int | Shares without intelligence gate |
| `actual_quantity` | int | Shares after gate (same as baseline — gate never modifies size, only blocks) |
| `candidate_snapshot_id` | text | Canonical snap ID linking to the freeze-time candidate set |
| `decision_timestamp` | timestamptz | When the entry decision was made |
| `lever_effects` | jsonb NOT NULL DEFAULT `'[]'` | Per-lever counterfactual attribution (migration 0079). Ordered array, one object per post-allocation size lever, in application order. Rows written before 0079 hold `[]` |

`actual_quantity` can be below `baseline_quantity`: the alt-agi levers (doubtful tier,
regime, predicted return, model haircut) reduce size. `lever_effects` says which one did
what. Each element (`orb_entry.LeverEffect.as_dict()`):

| Key | Type | Meaning |
|---|---|---|
| `lever_id` | text | `doubtful_sizing`, `market_regime_rule`, `regime_sizing`, `predicted_return_scaling`, `model_haircut`, `risk_budget_cap` (this order) |
| `source` | text | `"alt-agi"` (an AI lever) or `"rule"` (deterministic: SPY<SMA200 / VIX, risk-budget cap) |
| `mode` | text | `"active"` (lever enabled), `"off"` (gate inactive, or disabled by `ALT_AGI_LEVERS_ENABLED` / `ALT_AGI_LEVERS_DISABLED`). `"shadow"` is reserved; no lever uses it |
| `applied` | bool | The lever changed the real quantity |
| `qty_before` / `qty_after` | int | Real quantity before / after this lever. Not applied → equal. `qty_before` of each element equals the real quantity left by the previous one; the last `qty_after` is `actual_quantity` |
| `factor` | text or null | Decimal factor applied (e.g. `"0.5"`), null when not applied |
| `detail` | text or null | Inputs, e.g. `tier=doubtful` or `direction=0.75,tail=1,rule_factor=1` |

`regime_sizing` is the haircut alt-agi's direction/tail factors add on top of the rule
(`market_regime_rule`). Its `qty_before` is the rule-only quantity, so `qty_before -
qty_after` is exactly what alt-agi removed, despite `min()` and the 0.5 floor.

Synthetic example (doubtful tier, alt-agi direction 0.75, 100 baseline shares):

```json
[
  {"lever_id": "doubtful_sizing", "source": "alt-agi", "mode": "active", "applied": true,
   "qty_before": 100, "qty_after": 50, "factor": "0.5", "detail": "tier=doubtful"},
  {"lever_id": "market_regime_rule", "source": "rule", "mode": "active", "applied": false,
   "qty_before": 50, "qty_after": 50, "factor": null,
   "detail": "spy_below_sma200=False,vix_stress=False"},
  {"lever_id": "regime_sizing", "source": "alt-agi", "mode": "active", "applied": true,
   "qty_before": 50, "qty_after": 37, "factor": "0.75",
   "detail": "direction=0.75,tail=1,rule_factor=1"},
  {"lever_id": "predicted_return_scaling", "source": "alt-agi", "mode": "active",
   "applied": false, "qty_before": 37, "qty_after": 37, "factor": null,
   "detail": "tier=doubtful,predicted_return_pct=None,scale=None"},
  {"lever_id": "model_haircut", "source": "alt-agi", "mode": "active", "applied": false,
   "qty_before": 37, "qty_after": 37, "factor": null,
   "detail": "model_tier=agent,open_positions=2,max_open_positions=20"},
  {"lever_id": "risk_budget_cap", "source": "rule", "mode": "active", "applied": false,
   "qty_before": 37, "qty_after": 37, "factor": null, "detail": "cap=100"}
]
```

The `eligibility_exclusion` lever is a veto, not a size change: the entry is refused
before sizing, so no attribution row exists. It is recorded as the signal rejection
`orb_signals.decision = 'ELIGIBILITY_EXCLUDED:<reason>[,<reason>]'` (alt-agi reason codes,
sorted); symbols dropped from the universe before the freeze are in
`orb_sessions.session_stats->'eligibility'`. Its counterfactual outcome is unknown (the
trade never happened).

Exported per decision by `GET /api/v1/intelligence-export/decisions`
(`payload.decisions[].lever_effects`).

**Written by:** `orb_persist_entry._persist_attribution_safe()` as a fire-and-forget async task after the trading transaction commits

---

## FK Insert Ordering

`process_breakout_signal` enforces this exact order inside a single advisory-locked transaction:

```
1. orb_signals    — INSERT signal row (decision = ACCEPTED)
2. orb_positions  — INSERT position row (state = RESERVED)  ← FK to orb_signals
3. orb_reservations — INSERT reservation row               ← FK to orb_positions
4. [transaction commits]
5. executor.submit_entry() → Alpaca
6. orb_commands   — INSERT ENTRY command row (after broker returns broker_order_id)
7. orb_commands   — INSERT STOP command row  (OTO stop leg; no TARGET — ADR-008)
```

**Why this order?**
- PostgreSQL FK constraints are checked at statement time. Inserting a position before its signal — or a reservation before its position — raises an integrity error.
- The command rows are inserted **after** the broker returns order IDs (steps 6–8), so they carry the actual `broker_order_id` in their payload. This is correct: commands are written after the broker confirms intent, not speculatively.

**Code location:** `app/orb_persist_entry._insert_entry_to_db()`

---

## Advisory Lock Pattern

```sql
SELECT pg_try_advisory_xact_lock(hashtext('orb-entry:{session_id}'))
```

This runs at the start of the entry transaction in `process_breakout_signal`. It acquires a **transaction-scoped, session-unique advisory lock** on the session ID.

**Why it's needed:** Multiple IEX stream events can fire simultaneously for the same session (e.g., AAPL and NVDA both break out at 09:36 ET). Without the lock, two concurrent `process_breakout_signal` coroutines could both pass the idempotency check and both insert position rows — blowing through risk limits.

**What it protects:** The idempotency check (`SELECT state FROM orb_positions WHERE id=:pid`) and the subsequent INSERT. If the lock is not acquired (`pg_try_advisory_xact_lock` returns false), the signal is silently dropped (`signal_lock_contention` logged).

**What it does NOT prevent:** Two different symbols entering in the same session — only one advisory lock slot per session, but each signal for a *different* symbol gets a unique position_id, so the idempotency check handles per-symbol deduplication naturally.

---

## Data Retention

Migration `0074_orb_data_retention` adds:

**`orb_archive_old_sessions(cutoff_days INTEGER DEFAULT 90)`** — PostgreSQL function that deletes sessions (and cascades to positions and commands) older than `cutoff_days`. Runs in FK-safe order: commands first, then positions, then sessions. Returns row counts.

```sql
-- Archive sessions older than 90 days
SELECT * FROM orb_archive_old_sessions(90);
-- Returns: (archived_sessions, archived_positions, archived_commands)
```

**`orb_retention_summary`** — View showing total counts and oldest/newest sessions. Query this to assess DB growth before running the archive function.

```sql
SELECT * FROM orb_retention_summary;
```

**Scheduled cleanup:** the `db-maintenance` pod (`kube/maintenance.yaml` in rrbanda/alt-infra, deployed by its `ansible/deploy.yml`) runs `orb_archive_old_sessions(90)` every Sunday at 22:30 UTC, right after the nightly backup. For a one-off run with a different window use `ops/run_retention.sh <days>` in rrbanda/alt-infra.


### `orb_signals.lever_effects` (0080)

JSONB array, same shape as `orb_decision_attribution.lever_effects`. It is non-empty only on
a sizing refusal (`decision` `BELOW_MIN_QUANTITY_*`): the levers evaluated up to the step
that took the size below the minimum, so the last applied entry is the lever that blocked
the entry. It is exported in the SIGNALS snapshot (`payload.signals[].lever_effects`).
