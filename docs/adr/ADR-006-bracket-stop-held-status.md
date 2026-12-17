# ADR-006: Recognising "held" and "pending_replace" as Active Stop Statuses

**Status:** Accepted  
**Date:** 2026-12-05  
**Context:** Bracket order stop detection in `_accumulate_fill_data`

---

## Context

Alpaca bracket orders create stop and target legs in `"held"` status immediately after the entry order is submitted. These legs remain `"held"` until the entry order fills, at which point Alpaca activates them and their status transitions to `"new"`.

The original `has_active_stop` check in `_accumulate_fill_data` recognised only:

```python
status in ("new", "partially_filled", "accepted", "pending_new")
```

This created a timing window:

1. Entry order fills at Alpaca → WebSocket fill event fires
2. `handle_fill` calls `reconcile_position`
3. `_accumulate_fill_data` queries the bracket stop's status
4. Status = `"held"` (Alpaca hasn't activated the leg yet)
5. `has_active_stop = False`
6. `reconcile_position` calls `_place_or_restore_stop`
7. `_submit_stop_and_persist` POSTs a new stop order
8. Alpaca rejects with `HTTP 403` (bracket OCA already active)
9. `_emergency_close` triggered → also 403
10. Loop repeats every 30 seconds via `_periodic_reconciliation`

**Observed in production on 2026-12-04:** NET trade. After entry fill, the system entered a 403 storm lasting until the bracket stop naturally filled and closed the position. The orb-worker log showed repeated `emergency_close_failed symbol=NET attempt=0/1/2 err=403` for approximately 90 minutes.

Additionally, `"pending_replace"` is the status assigned when an amendment (e.g., the breakeven stop replacement in `_replace_stop_at_breakeven`) is in flight. If `_check_and_move_breakeven` initiates a replacement and `_periodic_reconciliation` runs during that window, the same `has_active_stop=False` → new stop → 403 chain could fire.

**Evidence the fix is correct:** Two other Alpaca services in this repository already handle `"held"`:
- `app/validation_worker.py:275` (ALT-MOM-01, removed 2026-12-17): `all(k["status"] == "held" for k in kids)`
- `app/research/momentum_bracket.py:110` (ALT-MOM-01, removed 2026-12-17): bracket legs explicitly created with `"held"` status

---

## Decision

Add `"held"`, `"pending_replace"`, and `"accepted_for_bidding"` to the `has_active_stop` status check in `_accumulate_fill_data`.

**Location:** `app/orb_fills.py:112-125`

```python
if (
    not is_terminal
    and ctype != "TARGET"
    and status in (
        "new", "partially_filled", "accepted", "pending_new", "held",
        "pending_replace",       # stop being amended (price/qty update in flight)
        "accepted_for_bidding",  # rare Alpaca status for stop orders on auction
    )
):
    has_active_stop = True
    active_stop_broker_id = os.broker_order_id
```

---

## Consequences

### Positive

- The 403 storm on bracket fills is eliminated. `has_active_stop=True` during the `"held"` window prevents spurious stop placement.
- `"pending_replace"` coverage eliminates a secondary 403 path during breakeven stop amendments.
- `"accepted_for_bidding"` is rare (auction-phase orders on illiquid instruments) but costs nothing to include.

### Negative

- If Alpaca returns `"held"` for a bracket leg that was actually cancelled server-side (a hypothetical API inconsistency), `reconcile_position` would miss placing a stop. This is acceptable — `_periodic_reconciliation` runs every 30 seconds and `_poll_orders_fallback` runs every 60 seconds; a missed cycle is tolerable versus the 403 storm.

---

## References

- Production incident: 2026-12-04, NET trade, `position_closed pnl=-272.26` (bracket stop did fill correctly despite the storm)
- Commit: `55d503a` (fix: 403 storm on bracket stop — three-part fix)
- Related: ADR-001 (bracket orders), `docs/adr/ADR-007-pnl-double-count.md`
