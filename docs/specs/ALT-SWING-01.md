# ALT-SWING-01 — Regime-gated relative-strength swing strategy (feature spec)

**Status:** **Stopped at Gate G1 (2026-12-23).** The pre-registered history test failed in development
(alt-data `T-2026-12-23-swing-relative-strength`, finding F-0009). The holdout is unopened, and no
live code will be built. The research code (`app/swing` pure core, `backtest/swing`) stays as the
tested harness for any future pre-registered idea.
**Date:** 2026-12-23
**Decisions:** made from the evidence, see §10 (the owner can override)
**Related:** ADR-009 (multi-strategy coexistence, proposed), alt-data pre-registration
`PR-2026-12-23-swing-relative-strength` (draft), F-0001/F-0007 (ORB frozen), F-0008 (daily
reversal and trend fail), `T-2026-12-21-swing-gap-and-go` (failed, see §2.3).

---

## 1. Problem and goal

The owner wants a second strategy beside ALT-ORB-01 and the D2 allocator. It should use swing
traders' methods, aim for **"profit, almost no loss"**, and above all **be profitable**:
a strategy without net profit is useless.

### 1.1 What the evidence says (research 2026-12-23)

Sources:
- practitioners' own published rules (Minervini, O'Neil, Kullamägi, Kell, Zanger, Clenow,
  Radge, Bensdorp, Antonacci, Alvarez/Connors);
- independent replications (QuanterLab, TuringTrader, QuantConnect, Teddy Koker, AmiBroker and
  WealthLab forums);
- practitioner interviews and press;
- the peer-reviewed literature (Faber; Kaminski & Lo; Han, Zhou & Zhu; Barroso & Santa-Clara;
  Frazzini, Israel & Moskowitz; McLean & Pontiff);
- our own 11 alt-data trials.

1. **Rules that recur across independent practitioner sources** (counts out of about 20):
   - market regime filter (7);
   - small fixed risk and cutting losers (6);
   - buying the strongest stocks (4);
   - low win rate with big winners, letting them run (4);
   - trailing on a moving average (3);
   - sizing down when losing (3).
2. **Nobody credible achieves "no loss".** Kullamägi, the best-documented swing trader alive,
   fell about 57% in 2022, by his own account because he ignored his regime rule. "Almost no
   loss" in practice means **small losses per trade, and a portfolio drawdown kept small by
   the regime filter, position caps and cash**.
3. **Costs decide everything at our scale.** Our own trials:
   - ORB: gross +0.03R, net negative at 10–15 bps per side.
   - Weekly reversal: gross 19 bps a week against 25–53 bps a week of costs.
   - Gap-and-go swing: flat.

   Annual cost drag ≈ two-way turnover × cost per side. A Qullamaggie-style breakout system
   entered on daily bars (10 slots, about 2-week holds) turns over 25–50× a year: **4–15% a
   year of drag**, more than any published gross edge. **Turnover must stay at or below about
   8× a year** (holds of 1–3 months).
4. **What survives replication:**
   - The **regime gate** (index trend → cash) is the part of every momentum system that holds
     up out of sample. It cut drawdowns from −55% to about −25–30%.
   - **Cross-sectional stock momentum** still works, but is thin since 2015. Clenow's rules
     match the equal-weight S&P (RSP) on stock selection, and QMOM's live record trails SPY.
   - **Single-stock short-term mean reversion** dies on costs.
5. **No long-only stock system kept max drawdown at or below 15% through 2020 out of sample**
   without a cash or T-bill buffer. The drawdown bar is met by construction: volatility-
   scaled sizing, an exposure cap and a drawdown throttle, with idle cash in BIL. Not by
   hoping the picks don't fall.

### 1.2 Decision: what ALT-SWING-01 is

A **slow, regime-gated relative-strength swing strategy on liquid US stocks**: a "position
swing" holding leaders for weeks to months. It uses the swing traders' recurring rules,
tuned for low turnover:

| Practitioner rule | How ALT-SWING-01 applies it |
|---|---|
| Trade only in a healthy market (Qullamaggie, Minervini, Clenow, Bensdorp) | entries only while SPY > SMA200; full exit to BIL when SPY closes below SMA200 × 0.97 |
| Only the strongest stocks in confirmed uptrends (Minervini trend template, Clenow ranking) | trend template filter, then rank by Clenow's 90-day exponential-regression slope × R² |
| Small fixed risk, cut losers without exception (all) | 0.75% of equity at risk per position, 2 × ATR(20) protective stop, never widened |
| Let winners run, trail them (Qullamaggie, Minervini, Clenow) | no profit target; exit on a close below SMA50 (variant S1) or SMA100 (S2), or when the stock drops out of the top ranks |
| Size down when losing (Minervini, Qullamaggie) | drawdown throttle: risk per position halves while strategy equity is more than 8% below its peak |
| Few, concentrated positions (Clenow 20, Minervini 4–10) | at most 12 positions, each capped at 12% of equity |
| Low turnover (cost evidence) | weekly review, monthly-only rank replacements, a rank buffer; target ≤ 8× a year |

**What is deliberately excluded:**
- **Intraday breakout entries:** unreplicable on daily bars, and the turnover is fatal at our
  costs.
- **Partial profit-taking at 2R:** it cuts the few big winners that pay for everything,
  the ADR-008 lesson.
- **Single-stock mean reversion:** dies on costs.

**The bar it must clear (profit, not just "positive"):**
1. CAGR ≥ BIL + 3 points net of costs.
2. Max drawdown ≤ 15%.
3. It must **beat the passive alternative at the same risk**: an RSP + BIL blend scaled to the
   same max drawdown. If it can't beat what a passive investor gets at equal risk, it is
   useless, and the pre-registration says so in advance.

**Non-goals:** live trading (permanently disabled); shorts; options; AI levers in v1;
changing ALT-ORB-01 (frozen, F-0007) or D2.

## 2. Domain design (what the strategy does)

### 2.1 Rules (v1 — the pre-registration fixes the exact numbers)

Signals use daily bars **after the close on day D**; orders execute on D+1.

- **Universe (D):**
  - US common stocks, non-ETF;
  - close ≥ $10;
  - 50-day average dollar volume ≥ $25M;
  - the 500 largest by 50-day dollar volume (a point-in-time S&P 500 proxy; no constituent
    history is available);
  - excludes IVV, IEF and BIL.
- **Trend template, all true on D:**
  - close > SMA50 > SMA150 > SMA200;
  - SMA200 above its value 20 sessions earlier;
  - close ≥ 0.75 × 52-week high.
- **Rank:** annualized slope of the 90-day log-price regression × R² (Clenow). Ineligible if
  the stock gapped more than 15% in the last 90 days.
- **Regime:**
  - new entries only while SPY close > SPY SMA200;
  - if SPY closes below SMA200 × 0.97, exit everything at the next open and hold BIL.
- **Review weekly (Fridays):**
  1. **Exits (any week):**
     - close < SMA50 (S1) or close < SMA100 (S2);
     - rank outside the top 100;
     - the trend template fails for 2 consecutive weeks.
  2. **Entries (only the first Friday of each month):** fill empty slots, highest rank first,
     from stocks ranked in the top 30 and passing every filter.
- **Orders:** limit-on-open on the next session (`opg`, limit = 1.02 × Friday's close), sized
  on Friday's close. An unfilled order expires and the slot waits for next month.
- **Protective stop:** entry − 2 × ATR(20), GTC, never moved down. It is raised to the entry
  price once the close reaches entry + 3 × ATR(20), so a big winner can't turn into a loss.
- **Size:** shares = floor(equity × risk / (2 × ATR20)).
  - risk = 0.75% of equity, or 0.375% while equity is more than 8% below its peak;
  - capped at 12% of equity, 12 positions and available cash;
  - skip if shares < 1.
- **Idle cash:** held in BIL (live: bought on the monthly entry day; backtest: BIL total
  return). The paper account pays no interest, so cash must sit in BIL to earn the T-bill yield.
- **Corporate events:** no entry if a split takes effect within 2 sessions. Before every split
  ex-date, held positions' stops are resubmitted at the split-adjusted price and quantity
  (Alpaca does not adjust them: DNR/DNC). GTC stops older than 80 days are re-armed (Alpaca
  cancels GTC orders at 90 days).
- **Earnings:** logged only in v1. There is no earnings history to backtest a blackout, and
  2 × ATR stops on 12 names limit the damage.

### 2.2 Expected profile, so nobody is surprised
- **Win rate:** 35–50%, with a few large winners carrying the year.
- **Typical loss:** about 0.75% of equity per losing position; overnight gaps can make it 2–3×.
- **Market behaviour:**
  - months fully in BIL during bear markets;
  - lags sharp V-shaped recoveries (2020, 2023), because the regime filter re-enters late.
- **Published replications of the closest design** (Clenow, 2006–2025): about 9.5% CAGR with
  −30% max drawdown, unscaled. Our version adds a drawdown throttle, position caps and BIL
  parking to reach ≤15%. The pre-registered test decides whether enough return is left.

### 2.3 Why this is different from what already failed
- **Gap-and-go** (failed) bought catalysts and held a fixed 10–20 days, with high turnover
  and no trend filter, ranking or trailing exit.
- **ORB and weekly reversal** failed on costs; this strategy is built for ≤ 8× a year.
- **The vol-targeted ETF trend** (failed on Sharpe) and **D2** (running) time the market only.
  ALT-SWING-01 adds stock selection, and must show that selection adds value over a passive
  blend at the same drawdown (pass rule 3).

### 2.4 Deliberate simplifications (data limits)

| Practitioner rule | v1 treatment | Reason |
|---|---|---|
| S&P 500 membership | top 500 by dollar volume | no point-in-time constituent history |
| EPS growth, sector group strength | dropped | no historical fundamentals or sectors (the TradingView map is current only, so it would look ahead) |
| Intraday entries | limit-on-open after the weekly review | daily bars; and turnover |
| Earnings blackout | logged only | no earnings history; live can't differ from the backtest |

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
  sizing.py       # ATR risk shares, drawdown throttle, caps — pure, Decimal
  exits.py        # stop / breakeven raise / trailing-SMA / rank / template / regime exits — pure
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
PLANNED ─► ENTRY_SUBMITTED ─► OPEN(GTC stop at entry−2ATR) ─► PROTECTED_BE(stop raised to entry)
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
   cash, caps, BIL parking, the drawdown throttle, the regime exit, costs per side, dividends,
   delistings (exit at the last price).
4. Fidelity checks for the simulator: no look-ahead (signals use data ≤ D only — a test
   shifts future bars and asserts identical decisions), deterministic outputs, a
   `fidelity.json` like ORB's.
   Fill order on each bar:
   - the open is resolved first: a gap through the stop fills at the open, and a gap through
     the target fills at the open;
   - then intraday, where the stop is assumed hit before the target if both are in range;
   - a raised (breakeven) stop takes effect from the next session.
5. Run development 2017–2023 (252-bar warm-up from the 2016-01 data start) → only if it passes, open the 2024–2026 holdout once →
   `trial.yaml` + finding in alt-data.

**Gate G1:** pass rule met (pre-registration). If not, record the failure and stop — the
plan says in advance that we do not tune and retry on the same data.

### Phase 2 — Design for live
1. Verify broker semantics on paper (extend `scripts/broker_semantics_check.py`):
   - An OPG limit entry fills in the opening auction only at or below its limit. It is
     rejected between 09:28 and 19:00 ET.
   - A GTC stop survives overnight.
   - A GTC stop plus a later market-on-open exit for the same shares: the stop must be
     cancelled first, or the exit is rejected for insufficient quantity.
   - Replacing a GTC stop (raise to breakeven) works.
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
| R1 | Overnight gap through the stop (−2R to −3R) | modelled in the simulator at the open; 0.75% risk; 12-position cap; 12% position cap; no entries before known splits/dividends |
| R2 | Survivorship bias in 2023–26 data inflates results | extend the delisting supplement before Phase 1 runs; report delisted exits |
| R3 | Backtest/live mismatch (two implementations) | one pure rule core used by both; shadow-mode parity gate |
| R4 | Shared-account netting with ORB | dedicated paper account (ADR-009 A) |
| R5 | Strategy fails like the others | pre-registered stop rule; no tuning on spent data |
| R6 | Splits leave unadjusted resting orders (Alpaca DNR/DNC) | pre-ex-date cancel-and-resubmit job; daily reconcile of stop price and qty; GTC re-arm at 80 days |
| R7 | Overfitting via many variants | 2 variants only (S1 SMA50 / S2 SMA100 trail); deflated Sharpe over all 12 daily-bar variants |
| R8 | Stock selection adds nothing over passive since 2015 (Clenow replications) | pass rule 3: must beat RSP + BIL at the same drawdown, or it is not built |
| R9 | Turnover creeps above the cost budget | turnover is a reported metric; monthly-only replacements, rank buffer (enter top 30, exit outside top 100) |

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
- Before every split ex-date, stops on held symbols are resubmitted at adjusted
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

## 10. Decisions (made 2026-12-23 from the evidence; the owner can override any)

| # | Decision | Choice | Why |
|---|---|---|---|
| D1 | Max drawdown pass bar | **15%**, plus it must beat RSP + BIL at the same drawdown | the owner's stated goal; "almost no loss" = small per-trade losses + capped drawdown; beating passive at equal risk is what makes it worth running |
| D2 | Account | **dedicated Alpaca paper account** (needed at G4) | a shared account leaves ORB stops rejected (ADR-009) |
| D3 | Strategy capital | **$25,000** | about 12 positions of about $2k: whole shares size cleanly |
| D4 | Risk per position | **0.75%**, halved in a >8% drawdown | inside the practitioner range (0.25–1%); the throttle is the "size down when losing" rule |
| D5 | Direction | **long-only** | shorts add borrow cost and squeeze risk; no evidence they help at our scale |
| D6 | Simplifications (§2.4) | **accepted for v1** | data limits; anything we can't backtest isn't enforced live |
| D7 | Name | **ALT-SWING-01** | |
| D8 | Design family | **slow relative-strength position swing** (not fast breakouts) | costs: turnover ≤ 8× a year is the only regime where a published gross edge survives our measured costs |
