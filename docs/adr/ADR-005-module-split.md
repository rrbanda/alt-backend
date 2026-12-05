# ADR-005: Module Split — orb_worker.py from Monolith to 15 Focused Modules

**Status:** Accepted  
**Date:** 2026-12-04  
**Context:** ORB codebase maintainability and testability

---

## Context

`orb_worker.py` accumulated all ORB trading logic as the codebase grew, reaching **3,900 lines** with:

- **18 module-level globals** replacing the original `ORBSessionState` dataclass approach
- Functions that could not be unit-tested without setting the global `_session` variable
- **Circular imports:** `orb_monitor` needed `_emergency_close` and `_should_move_to_breakeven` from `orb_worker`, but `orb_worker` imported from `orb_monitor`. Resolved via lazy imports at call time — a code smell indicating wrong ownership.
- No clear ownership boundaries: universe construction, signal validation, DB persistence, stop management, fill handling, and EOD logic all lived in one file
- Phase 1.3 of the original refactor introduced `_sess()` as a typed accessor, with a comment: *"Phase 1.4 (future): pass `_session` explicitly to functions for full testability"* — never completed

---

## Decision

Split `orb_worker.py` into **15 focused modules**, each with a single clear responsibility:

| Module | Responsibility |
|--------|---------------|
| `orb_worker.py` | Session orchestrator — `run_session()`, `main()`, startup only |
| `orb_session.py` | Session persistence, universe orchestration, OR collection branch |
| `orb_scan.py` | Pre-market scan candidates, catalyst ranking, ETF floor |
| `orb_or_collection.py` | OR data collection, candidate freeze, intel tiers |
| `orb_universe.py` | ADV-based universe, sector SMA, OR baseline |
| `orb_entry.py` | Breakout handler, `process_breakout_signal`, `_cancel_if_unfilled` |
| `orb_signal.py` | Signal validation, bracket pricing, preconditions |
| `orb_persist_entry.py` | Entry DB writes, attribution, bracket submission |
| `orb_stops.py` | Stop/target submission, emergency close, breakeven |
| `orb_fills.py` | Fill event handling, position close, residual cancellation |
| `orb_monitor.py` | `reconcile_position`, periodic polling, EOD exit helpers |
| `orb_eod.py` | EOD phase orchestration, `eod_liquidation` |
| `orb_restore.py` | F9 restart path — restore session state from DB |
| `orb_cleanup.py` | Prior-session residuals, orphan position close |
| `orb_utilities.py` | Shared helpers: ET timezone, `_et()`, `_wait_until()`, `_authorized()` |

**Session parameter threading** was implemented alongside the split: every ORB function accepts `session: ORBSessionState | None = None` with a `sess = session if session is not None else _sess()` fallback. Functions are now testable by passing a mock `ORBSessionState` without setting the global.

**Circular imports eliminated:** `_emergency_close` and `_should_move_to_breakeven` moved from `orb_worker` to `orb_monitor` (their canonical home — they operate on positions post-entry). Two lazy forwarders remain in `orb_stops` and `orb_fills` to avoid the residual `orb_stops/orb_fills → orb_monitor → orb_stops/orb_fills` cycle; these are call-time imports, not module-level.

---

## Consequences

### Positive

- Each function has a single clear responsibility and can be read in isolation
- All 15 modules are unit-testable by passing explicit `session=mock_session`
- The import graph is a DAG at module-load time (lazy forwarders are resolved at call time)
- `python -m mypy app/orb_*.py` covers all 15 modules; type errors surfaced during the split led to 7 additional bug fixes
- `orb_worker.py` dropped from 3,900L to 441L — it now reads as a session lifecycle description, not an implementation

### Negative

- Deeper import chains: a reader must follow more hops to find a function's implementation
- Two lazy forwarders remain (`orb_stops._emergency_close`, `orb_fills._emergency_close` both lazy-forward to `orb_monitor.reconcile_position`). These are documented in the module docstrings and are correct — they cannot be eliminated without redesigning the module boundary
- Callers that patch `_sessions` must now patch all modules that import it independently (e.g., both `app.orb_fills._sessions` and `app.orb_stops._sessions`, not just `app.orb_worker._sessions`). Documented in `docs/testing-guide.md`

---

## Alternatives Considered

**Keep the monolith:** Rejected. Unit testing required setting a global, making tests fragile and order-dependent. The circular import could not be resolved without moving functions.

**Partial split (extract only utilities and pure functions):** Rejected. Would not resolve the circular import or make the trading-path functions testable. The session param threading requires changes throughout the call stack regardless.

**Move to class-based design:** Considered briefly. Rejected — the asyncio cooperative scheduling model and the single-session-per-process design make the global `_session` accessor a natural fit. The explicit param threading achieves testability without the boilerplate of dependency injection frameworks.

---

## References

- Commits: `3846522` (Phase 1), `23aa6d3` (Phase 2), `7245ed5` (Phase 3), `9ca354c` (Phase 4), `c4e8438` (Phase 5)
- `docs/module-map.md` — full import DAG and routing tables
- `diagrams/orb-module-dependencies.png` — visual dependency graph
