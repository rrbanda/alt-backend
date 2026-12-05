# ADR-007: `was_first_close` — Preventing P&L Double-Counting Under Concurrent Reconciliation

**Status:** Accepted  
**Date:** 2026-12-05  
**Context:** Concurrent `reconcile_position` calls on the same position

---

## Context

`reconcile_position` is called from two concurrent asyncio tasks:

1. **WebSocket path:** `handle_fill` → `asyncio.create_task(reconcile_position(...))`
2. **REST polling path:** `_periodic_reconciliation` → `await reconcile_position(...)` for each active position (every 30 seconds)

Both tasks can independently observe that `remaining_shares == 0 and all_entries_terminal` and enter the close branch before either commits the CLOSED state transition. The sequence:

```
Task A (WebSocket):  compute remaining_shares=0  →  await _process_position_close(...)
Task B (REST poll):  compute remaining_shares=0  →  await _process_position_close(...)
```

The DB `UPDATE WHERE state NOT IN ('CLOSED')` in `_process_position_close` acts as a guard against the double DB write — only one task's UPDATE will find a row to modify. However, the P&L accumulation in `reconcile_position`:

```python
sess.realized_pnl += pnl_gross          # ← AFTER the await
sess.session_stats["gross_pnl"] += ...  # ← AFTER the await
```

...happened **after** the `await _process_position_close(...)` call. At that `await` point, asyncio can schedule the other task. Both tasks complete `_process_position_close` and both unconditionally accumulate P&L — doubling the session's realized P&L.

**Observed in production on 2026-12-04:** NET trade. `position_closed pnl=-272.26` appeared twice in logs. `session_pnl_update cumulative=-544.72` shown in the session summary — exactly double the actual loss. If the daily loss limit had been configured at $500, this would have falsely triggered it and blocked all remaining entries for the session.

---

## Decision

`_process_position_close` returns `bool` indicating whether this call performed the **first** in-memory CLOSED transition.

The critical property: the `is_terminal()` check and the `transition(CLOSED)` call are executed with **no `await` between them**:

```python
# In _process_position_close (after DB awaits complete):
was_first_close = False
if position_id in active_positions and not active_positions[position_id].is_terminal():
    active_positions[position_id].transition(ORBPositionState.CLOSED)
    was_first_close = True
if not was_first_close:
    return False
# ... logging, metrics, residual cancels ...
return True
```

Because asyncio is cooperative and cannot interleave two coroutines without an `await` point, the check-and-set block is **atomic at the asyncio cooperative level**. The first task to reach this block sets `was_first_close=True`; the second sees `is_terminal()=True` and returns `False`.

P&L accumulation in `reconcile_position` is gated on the return value:

```python
was_first_close = await _process_position_close(...)
if was_first_close:
    sess.realized_pnl += pnl_gross
    sess.session_stats["gross_pnl"] += int(round(pnl_gross * 100))
```

**Location:** `app/orb_fills.py:_process_position_close`; `app/orb_monitor.py:reconcile_position:171`

---

## Consequences

### Positive

- P&L is accumulated exactly once per trade, regardless of how many concurrent `reconcile_position` calls observe `remaining_shares=0`
- The daily loss limit (`_check_daily_loss_limit`) cannot be falsely triggered by a doubled P&L
- The fix is provably correct under asyncio's cooperative scheduling model — no locks or additional synchronisation primitives are required
- The DB guard (`WHERE state NOT IN ('CLOSED')`) remains as a defence-in-depth measure against races with non-asyncio paths (e.g., external tools updating DB state)

### Negative

- The correctness argument depends on asyncio's cooperative scheduling guarantee. If this code were ever moved to a multi-threaded executor (e.g., `asyncio.to_thread`), the guarantee would not hold. This is a constraint on future execution model changes — noted in `app/orb_fills.py` module docstring.
- `_process_position_close` now has a boolean return value that callers must handle. Source-inspection tests that check for specific log messages around position close must account for the duplicate-close silent path.

---

## Atomicity Proof

Python's Global Interpreter Lock (GIL) provides thread-safety for attribute access on Python objects, but that is not what this fix relies on. The guarantee is asyncio-specific:

> An asyncio event loop runs coroutines cooperatively on a single thread. A coroutine can only be interrupted (and another coroutine scheduled) at an `await` point.

The check-and-set block:
```python
if position_id in active_positions and not active_positions[position_id].is_terminal():
    active_positions[position_id].transition(ORBPositionState.CLOSED)
    was_first_close = True
```

...contains no `await`. Therefore, once Task A enters this block, Task B cannot execute until Task A completes the entire block. This is a standard asyncio programming technique — the same approach used in asyncio's own `Lock` and `Event` implementations.

---

## References

- Production observation: 2026-12-04, `session_pnl_update cumulative=-544.72` (double of actual -$272)
- Commit: `97fe9c3` (fix: 10 bugs from concurrency, EOD, and config audits)
- Related: `docs/adr/ADR-006-bracket-stop-held-status.md`
- Python asyncio cooperative scheduling: https://docs.python.org/3/library/asyncio-task.html#coroutines
