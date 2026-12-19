# ALT-ORB-01 Architecture

This document explains how the system is designed, why key decisions were made,
and what a new engineer needs to understand before touching trading-critical code.

---

## 1. Session Lifecycle

Each trading day is one **session**. A session has a deterministic ID derived from
`SHA256(session_date + scope + strategy_version + config_digest)`. The same session on
the same day always produces the same ID — this is the foundation of the F9 idempotency
guarantee.

### Phase timeline

```
Time (ET)       Event                           Code entry point
─────────────────────────────────────────────────────────────────────────────────
~08:00          Worker wakes (open − 90 min)    orb_worker.main()
~08:00          Provisional universe (scan/ADV) orb_session._build_fresh_universe()
                + MarketRegime fetch (usually   orb_or_collection._refresh_market_regime()
                  nothing valid yet)
09:25           Universe frozen from LATEST     orb_session._refreeze_universe_from_latest_scan()
                alt-agi scan (provisional kept  (RULE_MANIFEST universe_freeze_et; sector cap 6,
                on failure/timeout), DB written  ADV ≥ 1M, ATR > $0.50)
09:30           OR window opens                 orb_session._session_or_collection_branch()
09:30–09:35     Opening range observed          orb_or_collection._collect_or_rest_batch()
                                                + IEX WebSocket stream
09:35:30        Candidates frozen               orb_or_collection.finalize_candidates()
09:35:30        Intel tiers + regime fetched    orb_or_collection._fetch_intel_tiers_at_freeze()
09:39:30        Intel tier + regime refresh     orb_session._delayed_tier_refresh()
09:35–close-30m Breakout detection loop        orb_entry.on_breakout_handler() (IEX stream)
                60s confirmation window         orb_entry._confirm_and_enter()
                Signal processing               orb_entry.process_breakout_signal()
                Stop = OTO leg on entry; restore orb_stops._place_or_restore_stop()
                (no profit target — exit_rule stop_or_eod, ADR-008)
close-30m       Entry cutoff                    orb_eod._session_eod_phase()
close-15m       EOD liquidation begins          orb_eod.eod_liquidation()
close            Market close
close+5m        Final REST reconciliation       orb_monitor._periodic_reconciliation()
close+5m+       Session stats persisted         orb_eod._session_post_cleanup()
```

**Timing constants** (from `app/research/alt_orb.py:RULE_MANIFEST`):

| Constant | Value | Source |
|----------|-------|--------|
| Opening range | 09:30–09:35 ET | Zarattini 2024 (published) |
| Candle confirmation | 60 seconds | Zarattini 2024 (published) |
| Entry cutoff | close − 30 min | ALT adaptation |
| EOD liquidation | close − 15 min | ALT adaptation |
| Entry TTL | 60 seconds (initial), 600s (retest), capped at the entry cutoff | ALT adaptation |
| RVOL threshold | ≥ 1.0 | Zarattini 2024 (published) |

### F9 restart path

If the process crashes mid-session, the next container start detects an existing
`frozen_at IS NOT NULL` session for today in `orb_sessions` and runs the **restore branch**
instead of the fresh-session branch:

```
run_session()
  → SELECT id FROM orb_sessions WHERE session=today AND frozen_at IS NOT NULL
  → if found: _session_restore_branch()   ← F9 path
  → if not:   _build_fresh_universe()     ← fresh path
```

`_session_restore_branch` (`orb_restore.py`):
1. Restores `ORBSessionState` from DB (candidates, positions, stats, sector SMA)
2. Recomputes `vwap_or`, `cand_snap_id`, intel tiers
3. Recreates the IEX WebSocket stream, seeding it with frozen OR data
4. Calls `_reconcile_broker_state` to re-arm TTL cancel tasks and handle fills
   that occurred during the outage window

---

## 2. Dual State Model

The system maintains state in two places simultaneously. Understanding which is
authoritative for what is essential before modifying any trading logic.

### In-memory: `ORBSessionState`

Lives in `app/execution/intents.py`. Created fresh at `run_session()` start,
discarded when the session ends. **Lost on crash** — reconstructed via F9 restore.

```python
@dataclass
class ORBSessionState:
    session_id: str
    session_date: date
    active_positions: dict[str, ORBPosition]  # position_id → ORBPosition
    session_entries: set[str]                 # symbols that have attempted entries
    candidates: list[dict[str, Any]]          # frozen at 09:35
    or_data: dict[str, dict[str, Any]]        # raw OR observations
    intel_tier: dict[str, str]                # symbol → "approved"|"doubtful"|"unranked"
    realized_pnl: Decimal                     # session cumulative P&L (loss limit)
    session_stats: dict[str, Any]             # dashboard counters
    new_entries_open: bool                    # False after entry cutoff
    # ... (sector_sma_state, intel_consumer, pending_confirmations, etc.)
```

**Used for:** fast guards (is `sym in session_entries`?), concurrency coordination
(`eod_exit_attempted` flag), loss limit checks, dashboard metrics.

### Durable: PostgreSQL

The `observer` database is authoritative for all trading state. `orb_positions` is
the ledger; `orb_commands` is the audit trail of every broker interaction.

```sql
-- Core tables
orb_sessions        -- one row per trading day, frozen_at marks OR completion
orb_positions       -- one row per attempted position, tracks full lifecycle
orb_commands        -- one row per broker command (ENTRY, STOP, TARGET, EXIT, ...)
orb_signals         -- one row per breakout signal (accepted or rejected)
orb_reservations    -- capital allocation locks (released when CANCELED or CLOSED)
orb_opening_ranges  -- frozen OR data per symbol per session
orb_universe        -- candidate symbols for the session
orb_premarket_scans -- raw scan candidates before filtering

-- Intelligence tables
orb_decision_attribution  -- intelligence tier at entry time per signal
```

**Used for:** F9 restart, reconciliation, dashboard queries, attribution reporting.

### Divergence and reconciliation

After a crash, in-memory state is reconstructed from DB by `_restore_session_state_from_db`.
During a live session, in-memory and DB can transiently diverge:

- DB transitions are written **before** broker calls (persist-first pattern).
- `reconcile_position` queries DB + broker to authoritatively compute position state.
- If the DB says PROTECTED but the stop has filled (broker-side), the next reconcile
  will detect remaining_shares=0 and transition to CLOSED.

The rule: **never trust in-memory state alone for trading decisions**. Always confirm
with `reconcile_position` before acting on a position.

---

## 3. Explicit Session Parameter Threading

Every ORB function that accesses session state accepts an explicit `session` parameter:

```python
async def handle_fill(
    fill_event: dict[str, Any],
    executor: Executor,
    session: ORBSessionState | None = None,   # ← explicit param
) -> None:
    sess = session if session is not None else _sess()
    # use sess.active_positions, sess.session_entries, etc.
```

### Why this exists

Before the refactor, all functions called `_sess()` — a module-level global accessor
that asserts the global `_session` is set. This made unit testing impossible without
setting up module-level global state and tearing it down between tests.

With explicit params, unit tests pass a mock `ORBSessionState` directly:

```python
# test_reconcile_eod.py
mock_session = ORBSessionState(session_id="sess-test", session_date=date.today())
await reconcile_position("pid-123", mock_executor, session=mock_session)
# No global state involved
```

### The `_sess()` accessor

Still present in every ORB module as the fallback for the `None` case. It delegates
to `app.orb_worker._sess()` via a lazy import:

```python
def _sess() -> ORBSessionState:
    from app.orb_worker import _sess as _worker_sess
    return _worker_sess()
```

The global `_session` in `orb_worker.py` is set at the start of every `run_session()`
call and cleared at the end. The `assert _session is not None` in `_sess()` is a
correctness guard: it converts silent None-access bugs into immediate loud failures.

**Rule:** When calling an ORB function from production code inside `run_session()`,
always pass `session=sess` explicitly. The fallback exists for backward compatibility
and emergency hot-paths — not as a crutch.

---

## 4. Asyncio Concurrency Model

The session runs on a **single asyncio event loop** with cooperative scheduling. No
threads, no locks, no queues — just tasks that yield at `await` points.

### Concurrent tasks during the entry window

```
run_session()
├── trade_task      = create_task(_listen_trade_updates)      # WebSocket fills
├── recon_task      = create_task(_periodic_reconciliation)   # REST every 30s
├── poll_task       = create_task(_poll_orders_fallback)      # REST every 60s
├── intel_task      = create_task(_delayed_tier_refresh)      # fires once at +4min
└── [per breakout]  = create_task(_confirm_and_enter)         # 60s confirmation tasks
```

All tasks share one `ORBSessionState` object. Because Python's asyncio uses cooperative
scheduling, **context switches only happen at `await` points**. Code between awaits runs
atomically from the event loop's perspective.

### Why no locks are needed (almost)

Consider the `was_first_close` pattern in `_process_position_close`:

```python
# In orb_fills.py — after the DB update await:
was_first_close = False
if position_id in active_positions and not active_positions[position_id].is_terminal():
    active_positions[position_id].transition(ORBPositionState.CLOSED)
    was_first_close = True
```

There is no `await` between the `is_terminal()` check and the `transition()` call.
Therefore, asyncio **cannot** switch to another task between these two operations —
the check-and-set is atomic at the asyncio cooperative level. Two concurrent
`reconcile_position` calls for the same position (one from `handle_fill`, one from
`_periodic_reconciliation`) cannot both execute this block simultaneously.

The first task sets `state = CLOSED` and returns `True`. The second task sees
`is_terminal() == True` and returns `False`. Only the first caller accumulates P&L.

### The one real critical section: advisory lock

The only place where asyncio's cooperative guarantee is insufficient is `process_breakout_signal`,
which runs concurrent signals for different symbols in separate tasks. Two breakout tasks
could both pass the `sym in session_entries` guard and both attempt to insert the same
position row.

This is solved with a **PostgreSQL advisory transaction lock** inside the DB transaction:

```python
locked = await db.scalar(
    text("SELECT pg_try_advisory_xact_lock(hashtext(:key))"),
    {"key": f"orb-entry:{session_id}"},
)
if not locked:
    logger.warning("signal_lock_contention symbol=%s", sym)
    return
```

The lock is per-session (not per-symbol) because the allocation constraint requires
knowing the total open risk across all symbols. Only one entry can proceed through
allocation at a time.

---

## 5. Order Lifecycle

### Position state machine

```
                    ┌─────────┐
                    │RESERVED │  Allocation held, entry not yet submitted
                    └────┬────┘  (crash in ~50ms window → CANCELED at EOD)
                         │ submit_entry()
                    ┌────▼────┐
                    │SUBMITTED│  Entry order live at broker
                    └────┬────┘
           fill ◄────────┤─────────────────► expired/rejected → REJECTED
                         │
                    ┌────▼────┐
                    │PROTECTED│  Entry filled, stop-loss active
                    └────┬────┘
                         │
              ┌──────────┼──────────┐
              │                     │
         stop fills            EOD or         stop submission
         (broker-side)         emergency       fails → RECOVERING
              │                     │                │
         ┌────▼────┐          ┌─────▼────┐    ┌─────▼─────┐
         │ EXITING │          │ EXITING  │    │RECOVERING │
         └────┬────┘          └────┬─────┘    └─────┬─────┘
              │                   │                 │ retry
              └──────────┬────────┘           PROTECTED (if stop placed)
                         │
                    ┌────▼────┐
                    │  CLOSED │  P&L recorded, reservations released
                    └─────────┘

CANCELED — entry never filled, TTL expired or EOD cleanup
```

### Entry orders (OTO — stop leg only)

The entry order is submitted as an Alpaca **OTO** order (`order_class=oto`):
- **Entry leg** — limit buy at `OR_high + 0.025 × ATR14` (market for the ETF floor)
- **Stop leg** — stop-market sell at the stop reference (OR low)
- **No target leg** — `RULE_MANIFEST["exit_rule"] = "stop_or_eod"`: hold to the EOD
  flatten (ADR-008). The 2R take-profit was removed.

Alpaca activates the stop leg after the entry fills. The critical detail:
bracket stop legs have status **`"held"`** until the entry fills, then transition to
`"new"`. Code that checks for an active stop must include `"held"` in the recognized
active statuses — missing this caused the 403 storm observed in production (see
`ADR-006`).

The recognized active stop statuses in `_accumulate_fill_data`:

```python
status in ("new", "partially_filled", "accepted", "pending_new",
           "held",                  # bracket leg awaiting entry fill
           "pending_replace",       # stop being amended (price/qty update)
           "accepted_for_bidding")  # rare auction-phase status
```

### Entry TTL and the entry cutoff

Every working entry has an unfilled-cancel task (`orb_entry._cancel_if_unfilled`), scheduled
at submission, re-armed on an F9 restart and for an adopted lost-ack entry. Its TTL is capped
(`orb_signal.effective_entry_ttl`) so the cancel fires no later than the entry cutoff,
computed from `sess.session_close` (the exchange calendar close, so early closes are
covered). A 600 s retest entry submitted at close − 33 min therefore rests for 180 s, not
600 s, and cannot fill after the cutoff. `process_breakout_signal` refuses an entry with
fewer than `ENTRY_CUTOFF_MIN_TTL_SECONDS` left (`ENTRY_CUTOFF_TOO_CLOSE`), checked inside
the advisory lock, after the quote fetch.

### Risk-data staleness when flat

`risk_tick` marks `RISK_DATA_STALE` when the broker positions read behind unrealized P&L
fails for > 60 s. `orb_risk.entry_blocking_degraded_reason` ignores it while the session
has no non-terminal position (unrealized P&L is summed only over those, so it is 0). At
the last pre-broker gate the entry being submitted is excluded from that count. The rule
covers nothing else: `RISK_MONITOR_FAILING`, the realized loss limit, the kill switch and
halts are unchanged.

### Idempotency

Every broker command is persisted to `orb_commands` **before** the broker call:

```python
# persist FIRST
await db.execute(INSERT INTO orb_commands ... ON CONFLICT (id) DO NOTHING)
# then submit
await executor.submit_stop(StopIntent(..., client_order_id=cmd_id))
```

If the process crashes between persist and submit, the next `reconcile_position`
call finds the command row, queries the broker by `client_order_id`, and re-submits
or handles the fill — no duplicates, no orphaned stops.

---

## 6. Intelligence Integration

### How alt-agi connects

```
alt-agi container          alt-backend containers
┌──────────────┐           ┌────────────┐  ┌──────────────┐
│  alt-agi     │◄─────────►│  reader    │  │  orb-worker  │
│  :8090       │  HTTP     │  :18851    │  │  (no port)   │
│  intelligence-bridge     └────────────┘  │              │
│  network                                 │  HTTP polling │
└──────────────┘◄─────────────────────────►│  alt-agi:8090│
                                           └──────────────┘
```

Both services join the `intelligence-bridge` podman network. The orb-worker polls
alt-agi via HTTP (`ALT_AGI_API_URL=http://alt-agi:8090`). The reader is a separate
read-only FastAPI image that alt-agi polls to import backend ORB session data.

### Intel tier lifecycle per session

```
09:35:30  Candidates frozen → _fetch_intel_tiers_at_freeze()
          → HTTP GET alt-agi/v1/intelligence?snap_id=...
          → Response: {symbol: "unranked"|"approved"|"doubtful"}
          → Stored in sess.intel_tier

          At freeze time, alt-agi hasn't processed the CANDIDATES snapshot yet.
          Nearly all symbols return "unranked" at this point — this is expected.

09:39:30  _delayed_tier_refresh() fires (+4 min)
          → Same HTTP call, now alt-agi has completed its ranking pipeline
          → sess.intel_tier updated with real tiers (approved/doubtful/unranked)
          → This is when the intelligence gate becomes effective

          Every tier fetch also refreshes MarketRegimeAssessment (alt-agi
          publishes it ~09:35 ET; the pre-market fetch finds nothing valid).

Entry     process_breakout_signal() → compute_entry_size() (reduce-only):
          doubtful (gate_active): 50%
          one regime haircut = max(0.5, min(SPY<SMA200, VIX stress,
              alt-agi direction, alt-agi tail))   ← never multiplied
          predicted_return_pct (approved): scale clamped to [0.8, 1.0]
          model_id haircut (active_paper, deterministic-only → 85%)
          invariant: final_qty ≤ alloc.quantity, planned_risk ≤ risk budget
          (each step recorded in lever_effects — see "AI levers" below)
```

### Fail-open design

Unranked symbols (`"unranked"`) receive **full position size**. This ensures
that if alt-agi is unavailable, delayed, or hasn't ranked the symbol, the strategy
still trades at full size. Intelligence is a **sizing modifier**, not an entry gate.

Gate modes (`ALT_AGI_CONSUMER_MODE`):

| Mode | Behavior |
|------|----------|
| `disabled` | No intelligence — all signals at full size |
| `shadow` | Tiers fetched and recorded but sizing unaffected |
| `active_paper` | AI levers active (see "AI levers") |

### AI levers

alt-agi influences entries only through these levers. **The rule:** an alt-agi lever can
only reduce risk (size down, or veto an entry) or select within the strategy's rules. It
can never upsize, loosen a limit or add a trade: every factor is clamped to ≤ 1 and the
final invariant (`quantity ≤ alloc.quantity`, `planned_risk ≤ risk budget`) is
re-checked after all levers.

| lever_id | source | kind | mode | effect |
|---|---|---|---|---|
| `doubtful_sizing` | alt-agi | veto (size down) | active | doubtful tier × 0.5 |
| `market_regime_rule` | rule | size down | always active | SPY<SMA200 0.5, VIX stress 0.5 (min, floored at 0.5) |
| `regime_sizing` | alt-agi | veto (size down) | active | extra haircut from alt-agi direction / tail factors over the rule (same min and 0.5 floor) |
| `predicted_return_scaling` | alt-agi | select (size) | active, reduce-only | approved tier: `predicted_return_pct / 1.5` clamped to [0.8, 1.0]. Never upsizes: the value is a volatility measure, not a validated forecast |
| `model_haircut` | alt-agi | veto (size down) | active | × 0.85 when alt-agi fell back to its deterministic model and ≥ 60% of max positions are open |
| `risk_budget_cap` | rule | invariant | always active | clamp to the risk budget (should never fire) |
| `eligibility_exclusion` | alt-agi | veto (skip) | active | halted / split / illiquid symbols removed from the universe and refused at the entry gate |
| `catalyst_veto` | alt-agi | veto (skip) | active | `/v1/market-data/catalyst-vetoes` polled every 60 s after the freeze for candidates without an entry: a negative SEC filing since the prior close (S-1/F-1, 8-K 3.02 / 4.02 / 1.03, NT filings) refuses the symbol for the session (`CATALYST_VETO:<reasons>`). Debt-ambiguous filings (424B5, Form 25, 8-K 3.01) are log-only at alt-agi. Sticky, restored on F9, fail-open; 3 failed polls in a row → `catalyst_veto_unavailable` alert |

alt-agi levers act only in `active_paper`. Each entry records every lever's effect in
`orb_decision_attribution.lever_effects` (see `docs/data-model.md`), exported in the
DECISION snapshot, so alt-agi can measure whether each lever helps. An
`eligibility_exclusion` veto is recorded as the signal rejection
`ELIGIBILITY_EXCLUDED:<reasons>` (catalyst vetoes as `CATALYST_VETO:<reasons>`). Skip
levers have no trade; the nightly drift monitor replays the vetoed breakouts with the
engine and posts the simulated outcomes to alt-agi (`/v1/analytics/levers/skip-replays`),
which scores them as BAR_MODELED counterfactuals.

Sizing refusals (`BELOW_MIN_QUANTITY_*`) store the levers evaluated up to the rejecting
step in `orb_signals.lever_effects` (migration 0080, exported in SIGNALS), so alt-agi
counts the entries each lever blocked outright.

**Regime playbooks** (*propose* levers): `RULE_MANIFEST["regime_playbooks"]` (empty by
default) holds `{condition: {rule: value}}`, written only by a merged, backtest-validated
experiment PR. At session start (after `_check_spy_regime`) the worker applies the first
holding condition (`spy_below_sma200`, then `vix_stress`) to that session's entry cutoff,
EOD liquidation start and breakeven (`alt_orb.session_rules` → `ORBSessionState.rules`, a
frozen `SessionRules`; restored after an F9 restart; logged as `regime_playbook` and in `session_stats`).

**Minimum-quantity floor:** an alt-agi cut may shrink an entry down to the minimum
tradable size, never out of the trade (`orb_entry._agi_floor`). The doubtful cut runs before
the regime rule, so it floors at the smallest size that still clears the minimum after that
rule. Whenever the no-AI path would trade, the AI path trades too; only the strategy's own
rules reject. Floored steps carry `floored_at_min=true` in `lever_effects`.

**Kill switch and per-lever disable** (read once at session start, `orb_utilities.disabled_agi_levers()`):

- `ALT_AGI_LEVERS_ENABLED=false` bypasses every alt-agi lever (`mode: "off"`). Rule levers are unaffected.
- `ALT_AGI_LEVERS_DISABLED="lever_a,lever_b"` bypasses individual alt-agi levers. Unknown ids are logged and ignored; rule levers cannot be disabled.
- `ALT_AGI_DOUBTFUL_SIZING_ENABLED=false` (default `true`) is equivalent to disabling `doubtful_sizing`.

The nightly lever guard (`backtest/lever_guard.py`, host launchd job) reads alt-agi's lever
registry and, for an active alt-agi lever whose verdict is HURTS, opens a PR adding it to
`ALT_AGI_LEVERS_DISABLED` (and raises an ops alert). It never merges; a closed PR counts as
declined.

### Attribution

For every entry that passes all gates, `_persist_attribution_safe` is fired as a
background task (after the advisory lock commits) recording:
- Which intel tier the symbol was at freeze time
- What the consumption result was (`GATE_APPROVED`, `GATE_UNRANKED`, `DISABLED`)
- Candidate snapshot ID and content digest (links back to the specific snapshot
  that alt-agi ranked)

This attribution data powers the intelligence accuracy dashboard in the reader API.

---

## 7. Database Write Ordering

The FK constraint order is enforced in every entry:

```
1. orb_signals row       (signal_id — parent of everything)
2. orb_positions row     (position_id — references session, signal)
3. orb_reservations row  (references position)
4. orb_commands row      (references position)
```

All four inserts happen inside **one `BEGIN` transaction** that also holds the
advisory lock. If any insert fails, the entire transaction rolls back — no orphan
reservation rows, no positions without signals.

The `ON CONFLICT (id) DO NOTHING` on all inserts makes the entire sequence idempotent.
Running it twice (after a crash) is safe.

---

## 8. Key Invariants

These properties must hold at all times. If you change any of these modules, verify
all invariants still hold.

| Invariant | Where enforced |
|-----------|----------------|
| No live execution (`ALTOGUARDA_LIVE_EXECUTION_ENABLED` always false) | `app/config.py` validator raises `ValueError` |
| Account identity verified before trading | `run_session()` checks `account.id` against `ALTOGUARDA_PAPER_ACCOUNT_ID` |
| DB writes before broker calls | All `_submit_*` and `_insert_*` functions |
| Session entries prevent duplicate signals | `sym in sess.session_entries` check in `on_breakout_handler` |
| P&L accumulated exactly once per close | `was_first_close` boolean in `_process_position_close` |
| Advisory lock serializes concurrent entries | `pg_try_advisory_xact_lock` in `process_breakout_signal` |
| Reservations always released on cancel/close | `UPDATE orb_reservations SET state='RELEASED'` in `_process_position_close`, `eod_liquidation`, `_close_one_residual_position` |
| EOD exit blocks new stop placement | `eod_exit_attempted` flag in `ORBPosition` checked by `_place_or_restore_stop` |
| Broker stops recognized in "held" state | `"held"` in `has_active_stop` status set in `_accumulate_fill_data` |
| realized_pnl restored on F9 restart | `_restore_session_state_from_db` derives from `gross_pnl` counter |

---

## 9. Configuration Reference

The strategy is controlled entirely via environment variables. No config files at
runtime — secrets come from podman secrets (file-based, never env).

**Safety gates (checked at startup):**

```bash
ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED=true  # required or worker exits immediately
ALTOGUARDA_PAPER_ACCOUNT_ID=<uuid>         # required, verified against Alpaca before trading
INSTALLATION_ID=<string>                   # required when PAPER_AUTONOMOUS_APPROVED=true
                                           # (empty string causes session ID collisions between deployments)
```

**Risk limits:**

```bash
ALTOGUARDA_PAPER_MAX_ALLOCATED_CAPITAL_USD=ACCOUNT_EQUITY  # or a dollar cap
ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD=500                      # realized + unrealized; breach flattens; NONE = unlimited
ALTOGUARDA_ORB_MAX_OPEN_POSITIONS=20                       # non-terminal positions per session
ALTOGUARDA_PDT_MIN_EQUITY_USD=25000                        # below this, block entries at 3 day trades
```

**Market data:**

```bash
ALTOGUARDA_ORB_DAILY_BARS_FEED=sip   # split-adjusted daily bars; free SIP history, falls back to iex if refused
ALTOGUARDA_ALPACA_DATA_RPM=180       # client-side cap on market-data requests (Alpaca free limit is 200/min)
```

Data sources by purpose:

| Purpose | Source |
|---|---|
| ATR14, 20-day ADV, prior close, gap | SIP daily bars, `adjustment=split`, ending the prior session |
| Relative volume | IEX 09:30–09:35 volume ÷ 14-session IEX 09:30–09:35 baseline (TradingView RVOL is only a pre-market scan filter) |
| Liquidity cap in sizing | `liquidity_volume` = IEX OR volume ÷ (IEX 20-day ADV ÷ SIP 20-day ADV), share clamped to [0.01, 1] |
| Breakout confirmation and limit check | IEX last trade, must be under 60 s old; otherwise the signal is rejected |
| Opening range | Stream bars, or REST bars filtered to 09:30:00–09:34:59 ET |

The stream is capped at 30 symbols. QQQ and SPY get reserved slots and stocks fill the
remaining 28, so every frozen candidate is streamed.

**Intelligence:**

```bash
ALT_AGI_API_URL=http://alt-agi:8090
ALT_AGI_CONSUMER_MODE=active_paper   # disabled | shadow | active_paper
ALT_AGI_GATE_THRESHOLD=0.50           # approved iff rank/n <= t; <=0 or >=1 → all approved
ALT_AGI_DOUBTFUL_SIZING_ENABLED=true  # doubtful 50% (false = bypass doubtful_sizing)
ALT_AGI_LEVERS_ENABLED=true           # AI lever kill switch (false = all alt-agi levers off)
ALT_AGI_LEVERS_DISABLED=              # e.g. model_haircut,regime_sizing
ALT_AGI_PREMARKET_SCAN_ENABLED=true
```

---

## 10. What to Read Next

| Want to understand... | Read |
|-----------------------|------|
| Where specific functions live | `docs/module-map.md` |
| How to run tests | `docs/testing-guide.md` |
| How to deploy from scratch | rrbanda/alt-infra: `ops/DEPLOYMENT.md`, `kube/README.md` |
| Why bracket orders work the way they do | `docs/adr/ADR-001-bracket-orders.md` |
| Strategy parameters and their source | `app/research/alt_orb.py:RULE_MANIFEST` |
| DB schema | `migrations/versions/` (read in order) |
| Operational runbook | rrbanda/alt-infra `ops/RUNBOOK.md` |
