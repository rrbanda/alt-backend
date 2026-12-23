# ALT-SWING-01 — Trend-breakout swing strategy (feature spec)

**Status:** Draft, not approved. No strategy code may be written until Gate G1 passes.
**Date:** 2026-12-23
**Owner decisions pending:** see [§10](#10-decisions-the-owner-must-make)
**Related:** ADR-009 (multi-strategy coexistence, proposed), alt-data pre-registration
`PR-2026-12-23-swing-trend-breakout` (draft), F-0001/F-0007 (ORB frozen), F-0008 (daily
reversal and trend fail), `T-2026-12-21-swing-gap-and-go` (failed, see §2.3).

---

## 1. Problem and goal

The owner wants a second strategy, run beside ALT-ORB-01 and the D2 allocator: a swing
strategy (holds days to weeks) built for **"profit, almost no loss"**.

What that means in practice. Research on 2026-12-23 covered practitioners (Minervini,
O'Neil, Kullamägi, Kell, Zanger, Connors/Raschke) and the peer-reviewed literature
(Han/Zhou/Zhu, Kaminski & Lo, Barroso & Santa-Clara, Faber, McLean & Pontiff). It found
that no strategy has no losing trades; profitable swing traders win 25–50% of the time. Their
"almost no loss" comes from five mechanics, and this strategy is those five mechanics:

| # | Mechanic | Evidence |
|---|---|---|
| M1 | Fixed small risk per trade (0.25–1% of equity) | practitioner consensus; sizing math |
| M2 | Trade only leaders in established uptrends (trend template, near 52-week high) | George & Hwang 2004 (52-week high); Minervini |
| M3 | Breakeven stop early: sell part at +2R, move the stop on the rest to entry | Minervini, Kullamägi |
| M4 | Trailing exit on a short moving average; let winners run | Kaminski & Lo: stops add value only when returns persist |
| M5 | Market regime filter: no new entries when the market is weak | Faber 2007/2013: drawdowns roughly halved |

**Success (owner goal, 2026-12-21):** CAGR above about 4.5% net of costs, max drawdown at
or below the owner's bar (15% by default; the owner may tighten it — §10 D1), proven on
history (pre-registered dev window, then an untouched holdout), then 1–3 months of paper
trading that matches the backtest.

**Non-goals:** live (real-money) trading, which is permanently disabled; shorts; options;
intraday entries (see §2.4); AI levers in v1 (alt-agi reduce-only levers can come later
through the existing lever pattern); changing ALT-ORB-01 rules (frozen, F-0007) or D2.

## 2. Domain design (what the strategy does)

### 2.1 Rules (v1 — the pre-registration fixes the exact numbers)

All signals are computed **after the close on day D** from daily bars; orders execute on D+1.

- **Universe (D):** US common stocks, non-ETF; close ≥ $10; 50-day average dollar volume
  ≥ $20M; excludes the allocator's symbols (IVV, IEF, BIL).
- **Trend template (M2), all true on D:** close > SMA50 > SMA150 > SMA200; SMA200 above
  its value 20 sessions ago; close ≥ 1.30 × 52-week low; close ≥ 0.75 × 52-week high;
  6-month return in the universe's top 30% (relative-strength proxy for an RS rating ≥ 70).
- **Setup (tight base):** the 10-day high-low range ≤ 1.5 × ATR(20) (a volatility
  contraction); the base's high is the *pivot*.
- **Trigger:** close_D > pivot (prior 10-day high) on volume ≥ 1.5 × its 50-day average.
  Ranked by volume ratio; at most 3 new entries a day.
- **Regime (M5):** new entries only while SPY close > SPY SMA200 *and* SPY SMA10 > SMA20.
  Open positions are managed regardless.
- **Initial stop:** fixed on D, before the order is sent:
  - stop = max(lowest low over D−10..D, close_D − 1.0 × ATR(20)_D);
  - skip the trade if the stop is more than 8% below close_D.
- **Size (M1):** decided on D from close_D, because the D+1 open is unknown when the order is
  sent:
  - shares = floor(equity × 0.5% / (close_D − stop));
  - cap of 20% of equity per position, and 10 open positions;
  - skip if shares < 2, because the two lots need at least one share each.
  - Equity is the strategy's own capital (§4.3).
- **Entry:** limit-on-open on D+1 (`type=limit`, `time_in_force=opg`, limit = 1.03 × close_D)
  sent after the close on D.
  - **Timing:** Alpaca rejects OPG orders between 09:28 and 19:00 ET, so it is sent in the
    evening.
  - **No chasing:** the limit itself enforces the 3% cap.
  - **Unfilled:** the order simply expires.
  - **Fill at or below the stop:** exit at once (rare, but defined).
- **Protection:** OPG orders can't carry OTO/bracket legs, so the stops are sent as separate
  GTC orders the moment the entry fill is seen. Target: within 60 s (§8). That short gap at
  the open is the accepted cost of an auction entry.
- **Lots (M3):** the position is two lots.
  - **Lot A:** lot A = floor(shares/2). It sells at fill + 2R or at the stop (broker OCO, GTC).
  - **Lot B:** the rest, stop only (GTC).
  - **Breakeven:** when lot A's target fills, lot B's stop moves to the fill price, effective
    from the next session.
  - **Definition:** R = fill − stop.
- **Trailing exit (M4):** after lot A's target fills, sell lot B at the next open after
  the first close below SMA10 (variant S1) or SMA20 (variant S2).
- **Time stop:** if neither +2R nor the stop is reached within 15 sessions, exit at the
  next open (frees capital from dead trades).
- **Corporate events:** no new entry if a split takes effect within the next 2 sessions.
  Splits are announced weeks ahead, so the backtest uses the actual split date.
  - **Held positions:** Alpaca does not adjust or cancel bracket/OCO legs for corporate
    actions; they are DNR/DNC. Before every split ex-date, a daily job cancels and resubmits
    the stops and OCOs at the split-adjusted price and quantity. Otherwise an unadjusted stop
    triggers at once after a split.
  - **Dividends and earnings:** logged only in v1. There is no stock dividend or earnings
    history to backtest a filter (§2.4).
- **GTC expiry:** Alpaca cancels GTC orders 90 days after creation. Reconcile re-arms any
  stop older than 80 days.

### 2.2 Expected profile, so nobody is surprised

Win rate 30–45%; average win 2–3× average loss; frequent small losses (−1R or less, but
overnight gaps can cause −2R to −5R on a single trade); long flat periods in choppy
markets; months in cash during bear markets. Even Kullamägi reportedly had a ~57%
drawdown in 2022; the regime filter and 0.5% risk are what must keep this far smaller.

### 2.3 Why this is not a repeat of the failed gap-and-go trial

`T-2026-12-21-swing-gap-and-go` bought large gaps and exited on a fixed 10/20-day timer.
It had no trend template, no regime filter, no breakeven or trailing exit and no
risk-based sizing (stop hit 41–52%, market-adjusted R about −0.11 to −0.14). This
strategy adds those five controls. If it fails, we stop searching for swing setups on
this data and these costs (see the decision rule in the pre-registration).

### 2.4 Deliberate simplifications (data limits)

| Practitioner rule | v1 treatment | Reason |
|---|---|---|
| Intraday buy-stop above the pivot | limit-on-open next day after a close above the pivot | daily bars can't sequence intraday entry vs stop; minute bars cover only ~42 names a day |
| EPS growth ≥ 20%, sector group strength | dropped | no historical fundamentals or sector data (the TradingView map is current only — look-ahead) |
| IBD RS rating | 6-month return percentile | equivalent intent, computable from bars |
| Earnings blackout | logged, not enforced | live can see the calendar; the backtest can't, so enforcing it would break parity |

## 3. Reuse map

### 3.1 Reuse as-is

| Component | From | Used for |
|---|---|---|
| `Executor` protocol + `AlpacaExecutor` | `app/execution/base.py`, `alpaca.py` | broker access, idempotent `client_order_id`, `replace_stop`, `get_bars`, calendar, positions |
| `SimulatedExecutor` | `app/execution/simulated.py` | unit and characterization tests with no network |
| Paper-only enforcement | `app/config.py`, `ops/portable/runtime.py` | the same `ENVIRONMENT=paper` / live-refusal rules |
| Container placement pattern | alt-infra `kube/alt-backend/services.yaml` (allocator) | a `swing` container in the orb-worker pod (trading-path protections) |
| Long-running runner skeleton | `app/allocator/runner.py` | calendar-driven loop, `done` per-day guard, Prometheus endpoint, fail-closed errors |
| Ledger + daily NAV pattern | `alloc_ledger`, `credit_dividends`, `daily_ledger` | the strategy's own equity curve and dividends |
| Metrics | `app/metrics.py` (`prometheus_client`) | `swing_*` gauges and counters on its own port |
| Alerting | `app/alerting.py` `fire()` | orphan / reconciliation / stop-missing alerts |
| Desk events | `app/desk_events.py` + `contracts/desk-events.schema.json` | facts-only session events |
| Broker rejection classifier, ET helpers | `app/orb_utilities.py` | `classify_broker_rejection`, `_et()`, calendar helpers |
| Broker semantics checker | `scripts/broker_semantics_check.py` | extend with the swing order semantics (§5.2) |
| Migrations + grants | `migrations/`, `ops/portable/setup_db.py` | `swing_*` tables, `alt_paper_executor` grants |
| Research data | `~/.altoguarda/research/holdout_data` (daily SIP 2016–2026, split-adjusted) | the backtest |
| Survivorship supplement | `backtest_data_sb` (v3, 2016–2023-02) | delisted names; must be extended to 2026 (§6 R2) |
| Cost calibration | alt-data `calibration/C-2026-12-19-entry-slippage`, `C-2026-12-21-sip-quote-replay-orb` | per-side costs + 2× stress (F-0003) |
| Swing trade loop | `scripts/swing_gap.py` | next-open entry, gap-through-stop fill at `min(open, stop)` |
| Portfolio metrics | `scripts/daily_families.py`, `scripts/goal_portfolios.py` | CAGR, max DD, Sharpe, deflated Sharpe, BIL comparison, dividends |
| Pre-registration + trial records | alt-data `docs/preregistrations/`, `trials/*/trial.yaml` | the research gate |

### 3.2 Extend (additive only; no change to ORB behaviour)

- **`AlpacaExecutor` time-in-force.** Entry, stop and exit hardcode `time_in_force="day"`
  today (`alpaca.py:233,276,311`). A swing stop must survive overnight (`gtc`) and the entry
  is market-on-open (`opg`). Add new methods (`submit_opg_entry`, `submit_gtc_stop`,
  `submit_oco_exit`) rather than parameterizing the ORB methods, so the ORB call sites and
  their characterization pins are untouched.
- **`Executor` protocol:** add those methods; `SimulatedExecutor` implements them.
- **Role dispatch and broker secrets.** `ops/portable/runtime.py` is not reusable as-is:
  - **Role allowlist:** it raises `BROKER_SECRET_OUTSIDE_BOUNDARY` for any role outside
    `("orb-worker","api","allocator")` (`runtime.py:36`).
  - **Shared secret files:** it reads fixed secret files (`broker_key`, `broker_secret`,
    `broker_number`), so a `swing` container in the same pod would load ORB's account.
  - **Changes needed:**
    - add role `swing`;
    - map it to its own files (`swing_broker_key`, `swing_broker_secret`,
      `swing_broker_number`) on a separate mount;
    - make the start-up account-number check mandatory, refusing to run on a mismatch.
      Today only `orb_worker.py` checks it; the allocator doesn't.
- **Owner controls:** a new `app/swing/control.py` (pause / resume / kill on a
  `swing_controls` table, every request audited), modelled on `app/orb_control.py`.
  `orb_control` and `orb_controls` are not edited, so alt-infra's gated executor commands
  keep their meaning.
- **`contracts/deploy-contract.json`:** add role `swing` and its settings (regenerated by
  `scripts/gen_deploy_contract.py`).

### 3.3 Mine, don't resurrect: ALT-MOM-01

ALT-MOM-01 was a swing momentum strategy (about 8,300 lines, last complete at `604b43c`). It
was removed on 2026-12-17 because it was inactive and never deployed, and its
ticket / gate / underwriter machinery was far heavier than an autonomous paper strategy
needs. Read these for overnight-order handling only, and rewrite what is useful:
`app/brokers/momentum_oco.py` (overnight OCO), `app/services/swing_universe.py`,
`app/services/swing_cost_statement.py`, `app/services/momentum_calendar.py`.

### 3.4 Not reusable

- `backtest/engine.py`, `fills.py`, `fidelity.py`: 1-minute, single-day, ORB-record shaped
  ("No overnight positions"). Swing needs a daily portfolio simulator (§5.1).
- ORB session machinery (`ORBSessionState`, `orb_session`, F9 restore): built around one
  trading day. Swing state spans weeks; the DB is the only state (§4.4).

## 4. Architecture

### 4.1 Package layout (pure core, thin shell)

```
app/swing/
  __init__.py
  rules.py        # RULE_MANIFEST + digest (frozen dataclass), VERSION — pure
  indicators.py   # SMA, ATR, 52-week range, RS percentile — pure, numpy/pandas
  signals.py      # universe → trend template → setup → trigger → ranked candidates — pure
  sizing.py       # risk-based shares, caps, lot split — pure, Decimal
  exits.py        # stop / target / breakeven / trailing / time-stop decisions — pure
  plan.py         # today's intended actions from (positions, bars, rules) — pure
  store.py        # swing_* tables: the only state — raw SQL, async
  broker.py       # turns plan actions into Executor calls, idempotent ids
  reconcile.py    # broker vs DB repair, restart-safe
  runner.py       # calendar loop: after-close signals + evening OPG orders, fill→stops, split/GTC care
  metrics.py      # swing_* Prometheus series
backtest/swing/
  simulator.py    # daily portfolio simulator; calls app.swing.signals/sizing/exits/plan
  data.py         # survivorship-aware daily panel + costs
  report.py       # equity curve, CAGR, max DD, trade stats, fidelity.json
scripts/swing_trial.py  # runs the pre-registered variants, writes trial artifacts
```

**Parity by construction.** The backtest simulator and the live runner call the *same*
pure functions (`signals`, `sizing`, `exits`, `plan`). Only fills differ (simulated vs
broker). This is the lesson from ORB's fidelity work: never maintain two implementations
of the rules.

### 4.2 Position state machine

```
PLANNED ─► ENTRY_SUBMITTED ─► OPEN(lot A OCO + lot B stop) ─► RUNNER(lot B, stop at entry)
   │              │                    │                          │
   ▼              ▼                    ▼                          ▼
SKIPPED       CANCELED              CLOSED ◄──────────────────── CLOSED
                                     ▲
                    RECOVERING ──────┘  (lost ack / missing stop; reconcile by client_order_id)
```

Every transition is a DB write before (intent) and after (broker ack) the broker call.
Every broker order has a deterministic `client_order_id` = sha256(strategy, position_id,
leg, generation).

### 4.3 Coexistence with ALT-ORB-01 and D2 (ADR-009)

Running on ORB's shared paper account is unsafe:
- **Netting:** Alpaca nets positions per symbol. A swing long in a symbol ORB buys the same
  day mixes the two strategies' quantities.
- **Reserved shares:** a swing GTC stop reserves its shares. ORB's own stop or exit on that
  symbol is then rejected as insufficient quantity (`broker_semantics_check.py` check 3),
  leaving ORB's position unprotected.
- **False alerts:** ORB's sweep, EOD flat check and start-up orphan check
  (`orb_cleanup.py`, symbols ORB traded in the last 10 days) read broker quantities. **Recommended: a dedicated Alpaca paper account for
swing** (ADR-009 option A). Its own capital, buying power and positions mean no ORB code
changes and no netting.

Independently of the account:
- **Own tables** `swing_*` (§4.4), own `RULE_MANIFEST` digest, own `VERSION`.
- **Own controls**: pause / resume / kill scoped to `swing`; ORB's kill switch is unchanged.
- **Own process**: container `swing` in the orb-worker pod (same protections as the
  allocator), own metrics port (9111), own alert names (`swing_*`).
- **Symbol exclusions**: swing never trades IVV/IEF/BIL (allocator) and, while on a shared
  account (option B only), never a symbol with an open ORB position or ORB activity that day.
- **Deploy window** is unchanged: swing holds overnight, but a deploy restarts it only
  between sessions, and its stops live at the broker (GTC), so a restart never leaves a
  position unprotected.

### 4.4 Data model (migration 0084, design only)

- `swing_signals(id, day, symbol, features jsonb, decision, rule_digest)` — every
  candidate evaluated, accepted or refused, with the reason (measurement).
- `swing_positions(id, symbol, state, entry_day, entry_price, initial_stop, current_stop,
  qty_a, qty_b, r_usd, exit_reason, realized_pnl_usd, rule_digest, …)`.
- `swing_orders(client_order_id pk, position_id fk, leg, generation, broker_order_id,
  status, filled_qty, filled_avg_price, …)`.
- `swing_ledger(day pk, cash_usd, market_value_usd, nav_usd, open_positions)` — the equity
  curve the drawdown goal is judged on.
- `swing_controls` + `swing_control_events` (audit), mirroring `orb_controls` /
  `orb_control_events`.
- Grants to `alt_paper_executor`; bump `setup_db.py` expected version (and alt-infra
  `ansible/test.yml` in the same deploy).

## 5. Work plan and gates

No phase starts before the previous gate passes.

### Phase 0 — Owner decisions (§10). **Gate G0:** decisions recorded in this doc.

### Phase 1 — Prove it on history (research code only)
1. Commit the pre-registration in alt-data *before* any simulator code runs.
2. Extend the survivorship supplement to 2026-12 (R2), including point-in-time ETF flags so
   delisted ETFs can't enter the universe or the RS percentile; add total-return closes for SPY/BIL.
3. Build `app/swing/{rules,indicators,signals,sizing,exits,plan}.py` (pure, fully tested) and
   `backtest/swing/simulator.py` that drives them day by day: overlapping positions,
   cash, caps, lot A/B, costs per side, dividends,
   delistings (exit at the last price).
4. Fidelity checks for the simulator: no look-ahead (signals use data ≤ D only — a test
   shifts future bars and asserts identical decisions), deterministic outputs, a
   `fidelity.json` like ORB's.
   Fill order on each bar:
   - the open is resolved first: a gap through the stop fills at the open, and a gap through
     the target fills at the open;
   - then intraday, where the stop is assumed hit before the target if both are in range;
   - a breakeven stop takes effect the session after lot A's target fills.
5. Run development 2017–2023 (252-bar warm-up from the 2016-01 data start) → only if it passes, open the 2024–2026 holdout once →
   `trial.yaml` + finding in alt-data.

**Gate G1:** pass rule met (pre-registration). If not, record the failure and stop — the
plan says in advance that we do not tune and retry on the same data.

### Phase 2 — Design for live
1. Verify broker semantics on paper (extend `scripts/broker_semantics_check.py`):
   - An OPG limit entry fills in the opening auction only at or below its limit. It is
     rejected between 09:28 and 19:00 ET.
   - A GTC stop survives overnight.
   - OCO (limit + stop) on lot A and a stop on lot B can coexist with no INSUFFICIENT_QTY
     rejection.
   - Replacing lot B's stop works.
   - Open orders across a split or dividend are adjusted or cancelled.
2. Accept ADR-009 (account + controls). Finalize migration 0084.
3. Restart / failure-mode table: crash between intent and ack, lost ack, a stop missing
   at the broker, a partial fill, a halted symbol, a gap through the stop, a delisting, a
   broker outage during the evening OPG window or at the open, a split ex-date on a held
   symbol, a GTC stop reaching 90 days, a duplicate run after restart.
4. Engineering review (`/plan-eng-review`) of this spec + ADR.

**Gate G2:** owner approves the spec, ADR-009 and the failure-mode table.

### Phase 3 — Build the live shell behind a flag
`store`, `broker`, `reconcile`, `runner`, `metrics`; role `swing`; deploy contract;
`ALTOGUARDA_SWING_ENABLED=false` by default; `ALTOGUARDA_SWING_MODE=shadow|paper`.
Shadow mode computes and records every decision and intended order without submitting
anything. Run shadow for 10 sessions and diff against the simulator on the same days.

**Gate G3:** shadow decisions match the simulator (same candidates, sizes, stops) on
every day, or each difference is explained and fixed.

### Phase 4 — Paper trading (alt-infra deploy)
Enable `paper` mode on the swing account; 1–3 months. A weekly live-vs-backtest report
(fills, slippage, R per trade, drawdown) like ORB's drift report.

**Gate G4:** mechanics and costs match the backtest within the pre-registered tolerance.

## 6. Risks

| ID | Risk | Mitigation |
|---|---|---|
| R1 | Overnight gap through the stop (−2R to −5R) | modelled in the simulator at the open; 0.5% risk; 10-position cap; no entries before known splits/dividends |
| R2 | Survivorship bias in 2023–26 data inflates results | extend the delisting supplement before Phase 1 runs; report delisted exits |
| R3 | Backtest/live mismatch (two implementations) | one pure rule core used by both; shadow-mode parity gate |
| R4 | Shared-account netting with ORB | dedicated paper account (ADR-009 A) |
| R5 | Strategy fails like the others | pre-registered stop rule; no tuning on spent data |
| R6 | Splits leave unadjusted resting orders (Alpaca DNR/DNC) | pre-ex-date cancel-and-resubmit job; daily reconcile of stop price and qty; GTC re-arm at 80 days |
| R7 | Overfitting via many variants | 2 variants only (S1/S2); deflated Sharpe reported |

## 7. Coding standards (from day one)

Everything in `CLAUDE.md` applies (ruff E/F/I/UP/B/C901/BLE, complexity ≤ 15, mypy strict
on `app/` and `backtest/`, no broad `except` without a logged traceback or a reasoned
`noqa: BLE001`). In addition, for `app/swing/` and `backtest/swing/`:

- **Pure core, thin shell:** no I/O, clock or randomness in `rules/indicators/signals/
  sizing/exits/plan`; the clock and the executor are injected. `datetime.now()` appears only
  in `runner.py`.
- **Money is `Decimal`;** share counts are `int`; prices are rounded to the tick only at
  the broker boundary.
- **Frozen dataclasses** for rules, candidates, positions and plan actions; no dicts of
  `Any` crossing module boundaries.
- **Idempotency:** deterministic `client_order_id`s; every step can be rerun after a crash
  without a duplicate order.
- **DB is authoritative;** in-memory state is a cache rebuilt at start-up.
- **Fail closed for entries** (missing data → no entry), **never for protection** (a
  position without a live stop raises a critical alert and is re-protected or closed).
- **Tests:**
  - Unit tests for every pure function, including edge cases: gaps, a halted symbol, zero
    volume, the first 252 bars (warm-up).
  - A look-ahead test.
  - Characterization tests pinning the live order path (like `tests/characterization/`).
  - DB integration tests for `store`.
  - Coverage ≥ 85% on `app/swing/`.
- **Observability:** structlog event names `swing_*`, one metric per gate decision, every
  refusal recorded with a reason in `swing_signals`.
- **Docs:** `STRATEGIES.md`, `docs/module-map.md`, `docs/data-model.md`, `CLAUDE.md`
  module map and invariants updated in the same PR as the code.
- **ORB untouched:** no edits to `app/orb_*.py` or `RULE_MANIFEST`; the full existing suite,
  including the characterization pins, must pass unchanged.

## 8. Acceptance criteria (live, Phase 4)

- Every swing position has a working broker stop within 60 s of its entry fill, and at
  every daily reconcile.
- No swing order ever touches an allocator symbol or (on a shared account) an ORB symbol.
- Restarting the swing container at any point produces no duplicate orders and no
  unprotected position (tested by killing the container between intent and ack in shadow).
- Pausing or killing swing leaves ORB and D2 running, and vice versa.
- `swing_ledger` NAV equals broker account equity plus self-credited dividends, to the
  cent, every day (dedicated account), or the difference is alerted. Self-crediting follows
  the allocator's method; Alpaca paper does not pay dividends.
- The start-up account-number check refuses to run swing on any account but its own.
- Before every split ex-date, stops and OCOs on held symbols are resubmitted at adjusted
  prices. No GTC stop is older than 80 days.

## 9. What the coding agent needs

- The owner decisions in §10.
- **The swing paper account (option A).** The owner creates it in the Alpaca dashboard; its
  keys go into the alt-infra vault. I never handle the raw keys.
- **Permission to download data:** delisting / corporate-action data from Alpaca to extend
  survivorship to 2026; SPY and BIL dividends.
- **Pre-registration:** the owner reads it, then I commit it in alt-data before Phase 1 code
  runs.
- **Gate reviews:** time at G1–G4 to approve or stop.

## 10. Decisions the owner must make

| # | Decision | Recommendation |
|---|---|---|
| D1 | Max drawdown pass bar | 15% (stated goal), or tighter if "almost no loss" means 10% |
| D2 | Account: dedicated swing paper account (A) or shared with ORB + symbol locks (B) | A |
| D3 | Strategy capital (sizing base) | $25,000 |
| D4 | Risk per trade | 0.5% of strategy equity |
| D5 | Long-only v1 | yes |
| D6 | Accept the §2.4 simplifications (next-open entry, no EPS/sector) | yes, for v1 |
| D7 | Name | ALT-SWING-01 |
