# Glossary — ALT-ORB-01 Trading Backend

Domain terms for the opening range breakout strategy and its implementation.
Alphabetical order. Each entry includes the canonical code location.

---

## ADV (Average Daily Volume)

The 20-day average of a symbol's daily share volume multiplied by its closing price, expressed in USD. Used as a liquidity proxy — symbols with ADV below $1.5M are excluded from the universe. ADV is computed from daily bars fetched via `executor.get_bars()`.

**Code:** `app/orb_scan.py:_rank_scan_universe_by_catalyst` → `adv20` field  
**Example:** AAPL ADV ≈ $12B; a small-cap with ADV $200M may be excluded

---

## Advisory lock (`pg_try_advisory_xact_lock`)

A PostgreSQL transaction-scoped lock acquired with `SELECT pg_try_advisory_xact_lock(hashtext(:key))`. Used in `process_breakout_signal` to serialize concurrent breakout signals for the same session, preventing two simultaneous entries for the same `session_id`. The lock is released automatically when the transaction commits or rolls back.

**Code:** `app/orb_entry.py:process_breakout_signal` → SQL advisory lock line  
**Example:** Two breakout events fire within 10ms for the same session. The second call gets `locked=False` and returns immediately without inserting a position.

---

## ATR14 (Average True Range, 14-day)

A volatility measure: the 14-day exponential moving average of daily True Range, where True Range = max(high−low, |high−prev_close|, |low−prev_close|). Used to compute the entry limit price (OR high + 0.025 × ATR14) and the stop distance (0.10 × ATR14).

**Code:** `app/research/alt_orb.py:atr14`  
**Example:** ATR14 = $3.50 → entry limit = OR_high + $0.0875; stop distance = $0.35

---

## Bracket order

A single Alpaca API request (`order_class=bracket`) that atomically submits an entry limit order together with a stop-loss and profit-target as an OCA (One-Cancels-All) group. When the entry fills, the bracket legs activate automatically. If the stop fills, the target is cancelled, and vice versa.

**Code:** `app/orb_persist_entry.py:_record_bracket_submission`; ADR: `docs/adr/ADR-001-bracket-orders.md`  
**Example:** Entry at $377.68, stop at $373.33, target at $382.03 submitted as one request. Response contains `legs[0].id` (stop) and `legs[1].id` (target).

---

## Breakout

A price event where a symbol's ask price crosses above its OR high for the first time since the OR window closed. Detected by the IEX WebSocket stream (`app/brokers/orb_stream.py`) or confirmed via `_confirm_and_enter` after a 60-second candle-close wait.

**Code:** `app/orb_entry.py:on_breakout_handler`  
**Example:** OR high = $377.11. At 10:14 AM, ask = $377.68 → breakout event fires.

---

## Candle-close confirmation (60-second wait)

After a breakout event fires, the system waits 60 seconds (`candle_confirm_seconds` from `RULE_MANIFEST`) before fetching the current ask. If the ask is still above the OR high after 60 seconds, the breakout is confirmed and entry proceeds. If price retreats, the signal is rejected as a false breakout (`CANDLE_CLOSE_REJECTED`).

**Code:** `app/orb_entry.py:_confirm_and_enter`; `app/research/alt_orb.py:RULE_MANIFEST["candle_confirm_seconds"]`  
**Example:** Breakout at 10:14:00. At 10:15:00, ask = $396.36 > OR high $377.11 → confirmed. Entry proceeds.

---

## Catalyst-first universe

The candidate selection strategy that prioritises gap movers from a TradingView pre-market scan fetched from alt-agi, rather than the pure ADV top-30 fallback. Gap stocks (gap_pct ≥ threshold) fill the first 20 slots; remaining 10 go to highest-ADV non-gap stocks. ETF floor (SPY + QQQ) always appended last.

**Code:** `app/orb_scan.py:_rank_scan_universe_by_catalyst`, `build_universe_from_premarket_scan`  
**Example:** alt-agi returns 200 candidates. TV pass-1 filter (price > $5, ADV > 300k) narrows to 5 survivors. Gap stocks ranked by gap_pct fill top slots; QQQ/SPY added as floor.

---

## EOD exit (end-of-day liquidation)

The process of closing all open positions 15 minutes before scheduled market close (`session_close - timedelta(minutes=15)`). Steps: (1) cancel profit-target, (2) cancel stop, wait for terminal state, (3) verify broker holds shares, (4) submit market EXIT. Runs even if the stop filled during the cancel sequence.

**Code:** `app/orb_eod.py:eod_liquidation`; `app/orb_monitor.py:_eod_exit_one_position`  
**Example:** Market closes at 16:00 ET. EOD liquidation starts at 15:45 ET for all PROTECTED and EXITING positions.

---

## ETF floor

SPY and QQQ are always appended to the ORB universe regardless of scan results. They have documented ORB win rates (QQQ: 61%, +0.26R/trade per internal research) and valid setups on 100% of trading days. Added with `tv_rvol=1.0` (minimum qualifying threshold) so they never displace higher-RVOL individual stocks.

**Code:** `app/orb_scan.py:_add_etf_floor_to_universe`  
**Example:** Scan returns 5 individual stocks. After ETF floor: universe = 5 stocks + QQQ + SPY = 7 symbols.

---

## F9 restart

The crash-recovery path that reconstructs session state from PostgreSQL without losing the trading day. On startup, `run_session` checks for an existing `frozen_at IS NOT NULL` session in the DB. If found, `_session_restore_branch` restores candidates, positions, sector filter, snap IDs, and intel tiers from DB, reconnects the IEX stream, and re-arms TTL cancels. Named "F9" because it's triggered by the F9 keyboard shortcut in the original trading terminal metaphor.

**Code:** `app/orb_restore.py:_session_restore_branch`; `app/orb_worker.py:run_session` (F9 branch)  
**Example:** orb-worker container OOM-killed at 10:30 AM with 2 open positions. On restart, both positions are restored from DB, their stops are verified against Alpaca, and monitoring resumes within 30 seconds.

---

## `has_active_stop`

A boolean computed by `_accumulate_fill_data` from the status of all STOP commands for a position. `True` if any STOP command is in a non-terminal, non-TARGET active state. Used by `reconcile_position` to decide whether to place a new stop (`False` → place stop) or update position quantity (`True` → update qty).

**Code:** `app/orb_fills.py:_accumulate_fill_data:112-125`  
**Active statuses:** `"new"`, `"partially_filled"`, `"accepted"`, `"pending_new"`, `"held"`, `"pending_replace"`, `"accepted_for_bidding"`  
**Example:** Bracket stop in `"held"` state (not yet activated). `has_active_stop=True` → no duplicate stop placed. See ADR-006.

---

## Intel tier

The quality classification assigned to each candidate by alt-agi's intelligence pipeline. Three values: `"approved"` (high-quality catalyst, entry allowed), `"doubtful"` (weak catalyst, entry blocked when gate is active), `"unranked"` (no classification yet, fail-open). The tier dict is keyed by symbol and updated twice per session (at freeze + 4-minute delayed refresh).

**Code:** `ORBSessionState.intel_tier: dict[str, str]`; gate check in `app/orb_entry.py:on_breakout_handler`  
**Example:** `{"NET": "doubtful", "LSCC": "doubtful", "SPY": "approved"}`. NET breakouts blocked; SPY entries allowed.

---

## OCA group (One-Cancels-All)

An Alpaca order grouping where filling one leg automatically cancels the others. **Legacy for ORB:** before ADR-008, bracket entries paired a stop and a 2R target as OCA legs. Entries are now OTO (one-triggers-other): the filled entry triggers a single stop leg, and the position exits on that stop or the EOD flatten — there is no target leg to cancel.

**Code:** `app/orb_entry.py:_submit_bracket_with_recovery` (OTO entry, stop leg only); legacy `TARGET` rows are only cancelled, never written (`docs/data-model.md`)  
**Example:** Entry fills at 09:41; the stop leg goes live. Stop fills at 10:45 → position CLOSED. No stop fill → EOD flatten cancels the stop and sells at market.

---

## Opening range (OR)

The price range formed by the first 5 minutes of regular trading (9:30–9:35 AM ET). The OR establishes the high, low, open, and close of that 5-minute candle. Candidates whose price crosses above the OR high during the entry window are eligible for entry.

**Code:** `app/orb_or_collection.py:_collect_or_rest_batch`; `orb_opening_ranges` table  
**Example:** OR open = $376.80, OR high = $377.11, OR low = $374.50, OR close = $376.90. Bullish candle (close > open). OR high = $377.11 becomes the breakout trigger.

---

## OR high / OR low / OR close

- **OR high:** Maximum price reached during the opening range. The breakout trigger — price crossing above this triggers an entry signal.
- **OR low:** Minimum price during the opening range. Used as a secondary reference.
- **OR close:** Closing price at 9:35:00 AM. Used to determine candle direction (`is_bullish = or_close > or_open`). Only bullish candles qualify for entry.

**Code:** `ORBPosition.or_high` (from candidate), `app/orb_or_collection.py`  
**Example:** OR high $377.11; ask crosses to $377.68 at 10:14 → breakout.

---

## ORBPosition state machine

The position lifecycle: `RESERVED → SUBMITTED → PROTECTED → EXITING → CLOSED`. Terminal states: `CLOSED`, `CANCELED`, `REJECTED`. Recovery state: `RECOVERING` (order submitted but acknowledgment lost). Full diagram: `diagrams/orb-position-states.png`.

**Code:** `app/execution/intents.py:ORBPositionState`; `app/orb_monitor.py:reconcile_position`

---

## ORBSessionState

The in-memory container for all mutable per-session state. Created at `run_session()` start, discarded at session end. Lost on crash — reconstructed from DB via F9 restart. Passed explicitly as `session:` parameter to every ORB function to avoid global state.

**Code:** `app/execution/intents.py:ORBSessionState`  
**Key fields:** `active_positions`, `session_entries`, `candidates`, `intel_tier`, `realized_pnl`, `sector_sma_state`, `session_stats`, `attribution_tasks`

---

## Planned risk / actual risk

- **Planned risk:** `(entry_limit − stop_reference) × planned_quantity` — computed before order submission from the candidate's data. Used for capital allocation (`orb_portfolio.allocate`).
- **Actual risk:** `(actual_avg_entry − actual_stop_price) × actual_quantity` — the realized risk after fill. Used for breakeven stop calculation in `_should_move_to_breakeven`.

**Code:** `app/orb_signal.py:_check_entry_preconditions`; `app/orb_stops.py:_should_move_to_breakeven`

---

## Position ID

A deterministic SHA256 hash of `f"{session_id}:{symbol}:{attempt}"`. Deterministic so that if the system crashes after inserting the DB row but before receiving broker acknowledgment, the same position ID is computed on retry, hitting the idempotency guard (`SELECT state WHERE id=:pid`) rather than creating a duplicate.

**Code:** `app/orb_utilities.py:_position_id`  
**Example:** `sha256("236f7f47...session_id:NET:0").hexdigest()`

---

## Realized PnL vs unrealized PnL

- **Realized PnL:** Profit/loss from closed trades this session. Stored in `ORBSessionState.realized_pnl` (Decimal USD) and `session_stats["gross_pnl"]` (int cents × 100). Persisted to `orb_positions.realized_pnl_usd` on CLOSED transition. Used for the daily loss limit check.
- **Unrealized PnL:** Current mark-to-market profit/loss on open positions. Available via the live API (`/api/v1/live/positions`) computed from Alpaca's current_price. Not tracked internally.

**Code:** `ORBSessionState.realized_pnl`; `app/orb_monitor.py:reconcile_position` → `was_first_close` guard

---

## Rearm / re-entry

After a TTL cancel with no fill (entry order expired), the system allows one retry per symbol per session. `session_rearm_count[sym]` is incremented. If count < 2, `sym` is removed from `session_entries`, allowing a new breakout signal to trigger another entry attempt. After 2 attempts, the symbol is blacklisted for the session (`rearm_blacklisted` log).

**Code:** `app/orb_entry.py:_poll_cancel_until_terminal` → rearm block  
**Example:** NET entry at 10:14 expires (no fill in 60s). Rearm allows a second attempt. If that also expires, NET is blocked for the session.

---

## Reconciliation (`reconcile_position`)

The authoritative position state machine. Fetches all `orb_commands` for a position, queries broker state for each by `client_order_id`, accumulates fills, and decides the next action: close the position (`remaining_shares=0`), place/restore a stop (`no active stop`), or update quantity (`stop exists, partial fill`). Never relies on WebSocket events alone — always verifies against the broker.

**Code:** `app/orb_monitor.py:reconcile_position`  
**Example:** Stop fills at Alpaca. WebSocket event missed. Periodic reconciliation (every 30s) calls `reconcile_position`, sees `cum_sell_qty=remaining_shares=0`, closes position and books P&L.

---

## RESERVED state

The first state a position enters — set when `_insert_entry_to_db` writes the DB row under the advisory lock. Capital is reserved in `orb_reservations`. The entry order has NOT yet been submitted to Alpaca. If the process crashes after RESERVED but before SUBMITTED, the position stays RESERVED until EOD auto-cancels it and releases the reservation.

**Code:** `app/orb_persist_entry.py:_insert_entry_to_db`; `app/orb_worker.py:eod_liquidation` → RESERVED branch  
**Example:** Crash in the 50ms between DB insert and `executor.submit_entry`. On next session, EOD cleanup finds RESERVED position and cancels it, releasing capital.

---

## RVOL (Relative Volume)

Today's opening volume (through OR close) divided by the 14-session average opening volume for the same time window. RVOL ≥ 1.5 (configurable via `RULE_MANIFEST["rvol_threshold"]`) is required for a candidate to qualify. High RVOL indicates unusual institutional interest or a catalyst-driven move.

**Code:** `app/research/alt_orb.py`; `app/orb_or_collection.py:_compute_ranked_candidates`  
**Example:** Normally 50k shares in the first 5 minutes. Today: 120k shares → RVOL = 2.4 → qualifies.

---

## Session scope (`gate_scope`)

A string key that identifies this deployment: `f"{ENVIRONMENT}:{INSTALLATION_ID}"`. Used as the `scope` column in `orb_sessions` to partition sessions by deployment. Two deployments with the same scope would collide on session IDs (same SHA256 input) — prevented by requiring a non-empty `INSTALLATION_ID` when `ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED=true`.

**Code:** `app/config.py:Settings.gate_scope`; `app/config.py:validate_live_constraints`  
**Example:** `"paper:local-strategy-shadow"` for a local dev deployment.

---

## Session entries

A `set[str]` of symbol strings on `ORBSessionState`. A symbol is added when `process_breakout_signal` starts processing it (before order submission). Prevents duplicate entries within a session. Symbols are removed (re-armed) only after a TTL cancel with no fill and rearm count < 2.

**Code:** `ORBSessionState.session_entries`; `app/orb_entry.py:process_breakout_signal`  
**Example:** `{"NET", "LSCC"}` after two entry attempts. Any further NET breakout is ignored.

---

## Signal rejection

When a breakout signal fails validation, the rejection reason is persisted to `orb_signals` and logged. Common rejection reasons: `NO_ENTRY_LIMIT`, `PRICE_EXCEEDS_LIMIT`, `ENTRY_WINDOW_CLOSED`, `CANDLE_CLOSE_REJECTED`, `RELATIVE_WEAKNESS`, `ZERO_QUANTITY`, `DAILY_LOSS_LIMIT`, `UNRELATED_HOLDING_EXISTS`, `INTEL_GATE_BLOCKED`.

**Code:** `app/orb_persist_entry.py:_persist_signal_rejection`  
**Example:** `signal_rejected symbol=NET reason=RELATIVE_WEAKNESS stock_move=0.0040 spy_move=0.0152`

---

## Stop reference (`stop_reference`)

The planned stop price computed at candidate freeze time: `OR high − 0.10 × ATR14`. Stored in `orb_positions.planned_stop_price` before order submission. The actual stop submitted to Alpaca uses `stop_reference` in the bracket order. After fill, `actual_stop_price` is set from the fill data.

**Code:** `app/research/alt_orb.py`; `orb_positions.stop_reference` column  
**Example:** OR high $377.11, ATR14 $3.78 → stop_reference = $377.11 − $0.378 = $376.73

---

## Zarattini 2024

The academic paper implementing the ALT-ORB-01 strategy: Zarattini, Barbon, and Aziz, *A Profitable Day Trading Strategy for the U.S. Equity Market*, Swiss Finance Institute Research Paper 24-98 (2024). Establishes the 5-minute opening range, breakout trigger, long-only orientation, and risk parameters. ALT-ORB-01 excludes the paper's short positions, leverage, and borrowing.

**Code:** `app/research/alt_orb.py:RULE_MANIFEST` (tracks "Published rule" vs "Operational adaptation")  
**Reference:** https://papers.ssrn.com/sol3/papers.cfm?abstract_id=4729942
