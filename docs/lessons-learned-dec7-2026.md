# Lessons Learned — ALT-ORB-01 Dec 7 2026 Session

Debugging session covering a live paper trading day that uncovered 14 distinct defects.
Ordered latest-to-oldest as fixed. Use this as context before touching any ORB module.

---

## L14 · Attribution tasks cancelled before commit → all trades show "Unranked"

**File:** `app/orb_eod.py` — `_session_post_cleanup`

**What happened:** `_session_post_cleanup` immediately called `.cancel()` on every task in
`sess.attribution_tasks`. Tasks that were mid-commit when the session ended were killed,
leaving no rows in `orb_decision_attribution`. The Record page query uses a LEFT JOIN
with `COALESCE(d.intelligence_tier, 'unranked')`, so every trade fell back to Unranked.

**Fix:** `await asyncio.wait(pending_tasks, timeout=5.0)` before cancelling. Tasks that
finish within 5 s are allowed to commit; only genuine stragglers are cancelled.

**Rule for agents:** Any fire-and-forget task set that must commit before the session
ends should be flushed with a timeout, not hard-cancelled. Hard-cancel is correct only
for tasks that must NOT cross session boundaries (e.g. background pollers).

---

## L13 · `pnl_gross = 0` stored silently when fill prices are missing

**File:** `app/orb_monitor.py` — `reconcile_position`

**What happened:** The guard `if avg_exit > 0 and avg_entry > 0 else Decimal("0")`
silently stored `realized_pnl_usd = 0` when either fill price was not captured.
A profitable trade then appeared as a $0 close, zeroing `profit_factor` in the
Record page and making a win look like a break-even.

**Fix:** Added a `logger.warning("pnl_missing_fill_price ...")` before the guard so
the condition is visible in logs. The guard itself is correct — storing 0 is safer
than storing a wrong number — but it must be observable.

**Rule for agents:** Any code path that silently degrades a computed value to a safe
default (0, None, empty list) must emit at least a WARNING so the degradation is
diagnosable. Silent defaults in financial calculations are always wrong.

---

## L12 · `_emergency_close` creates short positions via OCA double-sell

**Files:** `app/orb_stops.py`, `app/orb_cleanup.py`, `app/execution/alpaca.py`,
`app/execution/base.py`

**What happened:** When `_emergency_close` submitted a market sell to flatten a
position, the bracket OCA stop order was still live at Alpaca. The OCA stop later
triggered, selling the same shares again on an already-flat account, creating a
-234 TTD short position that persisted overnight.

**Fix (three parts):**
1. `_emergency_close` now cancels `stop_order_id` from `orb_positions` and any
   TARGET broker IDs from `orb_commands` before submitting the market sell.
2. `_emergency_close` now calls `get_symbol_holding` before selling — if the broker
   already holds 0 shares the emergency sell is skipped (schedules reconcile instead).
3. Added `close_position(symbol)` to `Executor` and `AlpacaExecutor` using Alpaca's
   `DELETE /v2/positions/{symbol}` API, which handles both long and short positions.

**Rule for agents:** Whenever submitting an emergency/residual sell, cancel all OCA
bracket members first. Never assume OCA automatically cancels when an external order
fills — it does not.

---

## L11 · Orphan cleanup skips short positions (`qty <= 0`)

**File:** `app/orb_cleanup.py` — `_close_prior_session_residuals`

**What happened:** The startup orphan check had `if qty <= 0: continue`, meaning any
short position in the paper account (qty negative) was silently ignored. A -234 TTD
short from a double-sell race carried forward indefinitely.

**Fix:** Changed to `if qty == 0: continue`. For `qty < 0` (short), call
`executor.close_position(sym)` instead of `submit_exit` (which sends `side: sell` and
would double-down the short).

**Rule for agents:** Broker position quantity can be negative (short). Any code that
processes `qty` from `get_all_positions()` must handle the negative case explicitly.
`qty <= 0` as a "no position" check is wrong — only `qty == 0` is truly no position.

---

## L10 · Fix #4 guard blocked RECOVERING → PROTECTED healing

**File:** `app/orb_monitor.py` — `reconcile_position`

**What happened:** The initial RECOVERING → PROTECTED healing used
`if pos_row.get("state") == "RECOVERING" and active_stop_broker_id:` as the guard.
When the exception path (fix #2) set `has_active_stop = True` without setting
`active_stop_broker_id` (which stays None on exception), the guard blocked the
transition. DOCU remained stuck in RECOVERING after the first deploy.

**Fix:** Changed guard to use `_stop_evidence = active_stop_broker_id or
pos_row.get("stop_order_id")`. `stop_order_id` is written to `orb_positions` when
the bracket is recorded, providing evidence even when the broker lookup raises.

**Rule for agents:** When combining evidence from multiple sources (broker API + DB),
always provide a fallback chain. Never gate a healing path on a single field that may
be None due to a different error path.

---

## L9 · `session_stats["filled"]` incremented inside open transaction

**File:** `app/orb_persist_entry.py` — `_record_bracket_submission`

**What happened:** `sess.session_stats["filled"] += 1` was placed inside the
`async with _sessions.begin() as db:` block. If the transaction rolled back, the
in-memory counter was already incremented and never decremented — `filled` count
inflated permanently until the next crash-restart.

**Fix:** Moved the increment to after the `async with` block exits (after commit).

**Rule for agents:** In-memory session state mutations that mirror DB writes must
happen AFTER the transaction commits, never inside the transaction block. The
pattern is: `async with _sessions.begin() as db: ... (DB work)` → then update
in-memory state below the closing brace.

---

## L8 · `premarket_scan_persist_failed` — missing GRANT never applied

**File:** `ops/portable/setup_db.py` — `_setup_roles`

**What happened:** Migration `0071` added
`GRANT INSERT, UPDATE ON orb_premarket_scans TO alt_paper_executor IF EXISTS`.
The `IF EXISTS` guard silently skipped the grant every time because the
`alt_paper_executor` role is created by `setup_db.py` AFTER migrations run.
The premarket scan insert then failed with `permission denied` on every session.

**Fix:** Added `public.orb_premarket_scans` to the grant list in `_setup_roles`,
which runs after roles are created.

**Rule for agents:** Grants for new tables must go into `setup_db.py:_setup_roles`,
not into the migration file. Alembic migrations run before application roles exist —
`IF EXISTS` on the role name silently skips. `setup_db.py` is authoritative for
grants because it runs after role creation.

---

## L7 · `or_baseline_cache_write_error` — asyncpg rejects `::type` casts after named params

**File:** `app/orb_universe.py` — `_write_baseline_cache`

**What happened:** The query used `unnest(:syms::text[])` and similar patterns.
asyncpg's SQLAlchemy dialect interprets `::` immediately after a named parameter
(`:syms::text[]`) as a syntax error:
`ProgrammingError: syntax error at or near ":"`.

Same root cause existed in `app/orb_entry.py` with `jsonb_build_object('key', :lp::text)`.

**Fix (universe):** Replaced the batch `unnest()` pattern with per-row `VALUES (:symbol, ...)`
executed via `executemany`. Each row is a plain dict with no type casts.

**Fix (entry):** Removed `::text` cast from `jsonb_build_object` argument — Python string
parameters are already the correct type for JSONB storage.

**Rule for agents:** asyncpg (used via SQLAlchemy's asyncpg dialect) does not support
PostgreSQL type casts in the form `:param::type` within named-parameter queries.
If you need a type cast, either:
- Use a plain Python value and let PostgreSQL infer the type, or
- Use `CAST(:param AS type)` SQL syntax instead of `::type`.
Never write `:param_name::type_name` in an asyncpg query string.

---

## L6 · Session stats counters not incrementing live during session

**Files:** `app/orb_entry.py`, `app/orb_persist_entry.py`, `app/orb_monitor.py`

**What happened:** `session_stats["attempted"]` and `session_stats["filled"]` were
only updated at EOD, so the dashboard showed 0 entries during a live session.
`session_stats` was also only written to `orb_sessions` at EOD, so a mid-session
restart reset all counters to their last persisted state (usually zero).

**Fix (attempted):** Increment `sess.session_stats["attempted"]` immediately after
`sess.session_entries.add(sym)` in `orb_entry.py`.

**Fix (filled):** Increment `sess.session_stats["filled"]` after the bracket commit
in `orb_persist_entry.py` (outside the transaction — see L9).

**Fix (heartbeat):** Every 60 s, write `session_stats` to `orb_sessions` via the
existing heartbeat UPDATE in `orb_monitor.py:_periodic_reconciliation`.

**Rule for agents:** Any metric shown on a live dashboard must be maintained in
real time, not deferred to EOD. EOD-only persistence means mid-session restarts
lose all counters, corrupting analytics indefinitely.

---

## L5 · Race condition: WebSocket fill event vs `_record_bracket_submission` DB transaction

**Files:** `app/orb_fills.py`, `app/orb_stops.py`, `app/orb_monitor.py`,
`app/execution/alpaca.py`

**What happened (root cause):** This is the primary defect that caused DOCU and TTD
to enter RECOVERING state.

Sequence:
1. Entry order fills at Alpaca → WebSocket delivers fill event.
2. `handle_fill` creates `asyncio.create_task(reconcile_position(...))`.
3. Task is scheduled but does not run yet (cooperative multitasking).
4. `_record_bracket_submission` starts DB transaction T1:
   - UPDATE `state = 'SUBMITTED'`
   - INSERT STOP command
   - INSERT TARGET command
   - UPDATE `state = 'PROTECTED' WHERE state = 'SUBMITTED'`
5. At an `await` point inside T1, the event loop runs `reconcile_position`.
6. Reconcile reads `orb_commands` — T1 is not committed, so STOP command is invisible
   (READ COMMITTED isolation).
7. `has_active_stop = False` → calls `_place_or_restore_stop`.
8. `submit_stop` → Alpaca returns HTTP 403 (OCA group already exists from bracket).
9. Old `alpaca.py` returned `None` for all non-200 responses including 403.
10. Old `_place_or_restore_stop` treated None as failure → called `_emergency_close`.
11. `_emergency_close` submitted market sell → state → `RECOVERING` committed.
12. T1 resumes and commits: `UPDATE state='PROTECTED' WHERE state='SUBMITTED'` → 0 rows
    (state is now RECOVERING). Position stuck in RECOVERING.

**Five-part fix:**

| Fix | File | Change |
|-----|------|--------|
| #1 | `alpaca.py` | `get_order_state` and `get_order_state_by_broker_id` now call `r.raise_for_status()` instead of returning `None` for non-404 errors. |
| #2 | `orb_fills.py` | In `_accumulate_fill_data` exception handler: if a STOP/EXIT command lookup raises, set `has_active_stop = True` (conservative assumption). |
| #3 | `orb_stops.py` | In `_place_or_restore_stop`: HTTP 403 from `submit_stop` now schedules re-reconcile instead of calling `_emergency_close`. |
| #4 | `orb_monitor.py` | In `reconcile_position`: when `has_active_stop = True` and DB state is RECOVERING, UPDATE state → PROTECTED. Guard uses `active_stop_broker_id or pos_row.get("stop_order_id")`. |
| #5 | `orb_entry.py` | Increment `session_stats["attempted"]` live (see L6). |

**Rule for agents:** `asyncio.create_task()` creates a task that runs at the NEXT
`await` point. If you create a task while holding an open DB transaction, the task
can observe an incomplete view of the DB (READ COMMITTED). Never design a flow where
a task created from a fill event can run while the fill's bracket submission
transaction is still open.

The safe pattern: use `asyncio.ensure_future()` AFTER the transaction commits, or
structure the code so the reconcile task cannot interfere with the in-flight commit.

---

## L4 · `alpaca.py` returned `None` for all non-200/non-404 responses

**File:** `app/execution/alpaca.py` — `get_order_state`, `get_order_state_by_broker_id`

**What happened:** Both methods had `if r.status_code != 200: return None`. This
conflated "order not found" (404 → legitimately None) with "API error" (403, 429,
500 → should raise). Callers could not distinguish between a missing order and a
transient broker error — 403 OCA conflicts were silently treated as "order not found."

**Fix:** Changed to `if r.status_code == 404: return None` then `r.raise_for_status()`.
Callers now receive exceptions they can handle specifically.

**Rule for agents:** A method returning `Optional[T]` must only return `None` for the
semantic case of "not found." All error responses must raise so callers can distinguish
failure modes. Swallowing non-404 errors into None is a category error that propagates
silent corruption through the call chain.

---

## L3 · Mid-session deploys restart the container and re-trigger race conditions

**Operational (not a code defect)**

**What happened:** Four separate paper image builds were triggered during the live
Dec 7 session (once per fix). Each triggered a container restart mid-session:
- Each restart caused another race condition window for in-flight positions.
- Each restart reset `sess.realized_pnl` to what was last persisted in DB
  (which was 0, since the heartbeat fix hadn't deployed yet when restarts happened).
- PD's closed P&L of +$110.21 was lost from the in-memory counter on each restart.

**Rule for agents:** Never trigger a paper image build during market hours
(9:00 AM – 4:30 PM ET). Queue all fixes and deploy in a single build after market
close. Each mid-session restart:
1. Re-runs `_reconcile_broker_state` which re-fires fill events, potentially
   triggering new race conditions.
2. Resets all in-memory session state to whatever was last committed to DB.
3. Creates a new session-restore path that may interact badly with in-flight OCA orders.

The trigger command (`date > .github/paper-release-request`) should only be run
after 4:30 PM ET on trading days.

---

## L2 · `_cancel_if_unfilled` scheduling after session teardown

**File:** `app/orb_persist_entry.py` — `_record_bracket_submission`

**What happened (latent):** `asyncio.create_task(_cancel_if_unfilled(...))` was
created without passing `session=sess`. After session teardown, `_sess()` raises
`AssertionError` because `_session = None`. Fire-and-forget tasks that call `_sess()`
after the session ends crash silently.

**Fix:** Always pass `session=sess` explicitly to any task created in an ORB function.
The pattern `asyncio.create_task(fn(..., session=sess))` is mandatory.

**Rule for agents:** Every ORB function that creates a background task must pass
`session=` explicitly to that task. The `_sess()` module-level fallback only works
while `run_session()` is on the call stack. Tasks scheduled during a session may
outlive it — if they call `_sess()` after teardown, they raise `AssertionError`.

---

## L1 · `orb_positions.state` machine — RECOVERING is not terminal for EOD

**File:** `app/orb_eod.py` — `eod_liquidation`

**What was verified (not a defect):** Concern was that RECOVERING positions would be
skipped by EOD liquidation and left open overnight.

**Confirmed correct:** Line 114 of `eod_liquidation` explicitly includes RECOVERING:
```python
elif state in ("FILLED", "PARTIAL_FILLED", "PROTECTED", "RECOVERING", "EXITING"):
    await _eod_exit_one_position(...)
```

RECOVERING positions ARE liquidated at EOD. The state machine treats RECOVERING as
"position is real, shares are held, need exit" — not as "position is dead."

**Rule for agents:** When adding a new state to `ORBPositionState`, explicitly decide
whether it needs to appear in:
1. `eod_liquidation` (line 114) — does EOD need to sell these shares?
2. `_restore_session_state_from_db` — should this state be restored to `active_positions`?
3. `_reconcile_broker_state` — should restart reconcile touch these positions?

Omitting a state from any of these is a silent operational failure.

---

## Cross-cutting rules for coding agents

### asyncpg query syntax
- Never write `:param::cast_type` — use `CAST(:param AS type)` or rely on implicit typing.
- Use per-row `executemany` with `VALUES (:col1, :col2, ...)` instead of `unnest(:array::type[])`.

### Session state mutations
- Always mutate `sess.*` AFTER the transaction that persists the change commits.
- Never mutate `sess.*` inside `async with _sessions.begin() as db:`.
- Always pass `session=sess` to any `asyncio.create_task()` in an ORB function.

### Broker API error handling
- `get_order_state*` returning `None` means "order not found (404)" only.
- Any other HTTP error must raise so callers can branch on specific status codes.
- 403 from a stop submission = OCA conflict = bracket already active, not a failure.
- 429 from any submission = rate limit = retry with backoff, not failure.

### Executor protocol additions
- When adding a new broker capability, add it to both `Executor` (base.py) and
  `AlpacaExecutor` (alpaca.py). Tests use `SimulatedExecutor` which must also implement it.
- Use Alpaca's `DELETE /v2/positions/{symbol}` to close any position (long or short).
  `submit_exit` sends `side: sell` and will create a short if the position is already flat.

### Grants and migrations
- New table grants belong in `ops/portable/setup_db.py:_setup_roles`, not in migration files.
- Alembic migrations run before application roles exist. `IF EXISTS` guards in migration
  GRANT statements silently skip every time and are therefore useless.
- After adding a grant to `setup_db.py`, the next container start applies it automatically.

### Deployment discipline
- Do not trigger paper image builds during market hours.
- Run `python3 -m pytest -q ...` (see CLAUDE.md) and `mypy app/orb_*.py` before every push.
- Each paper image build triggers a container restart mid-session on the live worker.
  Batch all fixes into one build per day, deployed after market close.
