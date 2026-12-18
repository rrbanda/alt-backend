# ALT-ORB Backtest Tool — Implementation Spec

Status: ready to implement. Audience: the engineer or model writing the code.
Read this whole document before writing any code. Where it says **MUST**, do exactly that.
Where something is uncertain it is marked **VERIFY** — check it, do not guess.

---

## 0. Purpose and success criteria

Build an offline tool that answers one question with evidence:
**does the ALT-ORB opening-range-breakout strategy make money after realistic costs, and which
of the production code's changes from the published research help or hurt?**

The work has three stages. Each stage ends with a **STOP AND REPORT** checkpoint. Do not start
the next stage until a human has reviewed the report.

| Stage | Deliverable | Done when |
|---|---|---|
| 1. Data layer | Local cache of free Alpaca SIP daily + 5-min opening + 1-min intraday bars, 2016-01 → latest | Coverage report produced (§3.7), all data tests pass |
| 2. Engine + paper reproduction | Event-driven simulator, paper ruleset, metrics report | Paper-rules run is "roughly comparable" to the paper (§7.3), or a written explanation of why not |
| 3. Variant ablation | One run per production change, applied one at a time, with in-sample / out-of-sample split | Ablation table (§8.4) produced; final holdout run once |

Non-goals: no live trading, no changes to deployed code, no UI, no parameter optimization
beyond the variants listed in §8.

---

## 1. Hard rules

1. **MUST NOT modify** any of: `app/orb_*.py`, `app/execution/*`, `app/research/alt_orb.py`,
   `app/research/orb_portfolio.py`, `app/config.py`, `kube/*`, `migrations/*`. The backtest
   imports from them read-only. If you believe a production function is wrong, write it down
   in the stage report — do not fix it here.
2. **MUST NOT import** anything that touches the DB, the network at import time, or
   `app.config.settings` (it may require deployment env vars). Allowed production imports are
   listed in §4.2.
3. **No look-ahead.** Every decision at time `t` may use only data with timestamp `< t`
   (bars are labelled by their *start* time, so a 1-min bar labelled 10:05 is only known at
   10:06:00). This is enforced by tests (§9).
4. **Decimal for prices and money**, `int` for share quantities, exactly like production.
   Floats are allowed only in the metrics/report layer.
5. **Determinism.** Same data + same config ⇒ byte-identical trade log. No randomness unless
   a seed is in the config.
6. **Secrets.** Read `ALPACA_KEY_ID` and `ALPACA_SECRET_KEY` from the environment only
   (`os.environ`). Never write them to disk, logs, or the cache. Never commit `.env*` files.
7. **Label all results `BAR_MODELED`.** Reports must state they are simulated from bars, not
   broker fills.
8. Every module has unit tests; `ruff check backtest/ tests/backtest/` and
   `mypy backtest/ --ignore-missing-imports` pass with zero errors.

---

## 2. Repository layout

Create a new top-level package (not inside `app/`, so it is never deployed):

```
backtest/
  __init__.py
  config.py          # dataclasses: DataConfig, CostModel, StrategyParams, RunConfig + presets
  calendar.py        # trading days, open/close per day (half days) via pandas-market-calendars
  alpaca_data.py     # HTTP client: rate limiting, retries, pagination (the ONLY network code)
  cache.py           # Parquet read/write, manifest, idempotent resume
  download.py        # stage-1 orchestration: assets, daily, opening 5-min, intraday 1-min
  universe.py        # per-day pre-filter + stocks-in-play ranking
  fills.py           # fill model: stop entries, limit entries, stops, targets, EOD
  costs.py           # commissions, regulatory fees, slippage
  sizing.py          # parameterized sizing + parity wrapper around orb_portfolio.allocate
  engine.py          # day-by-day event loop, portfolio state, trade log
  variants.py        # named rule toggles for stage 3
  metrics.py         # performance statistics
  report.py          # markdown + CSV output
  cli.py             # `python -m backtest.cli <command>`
tests/backtest/
  test_calendar.py  test_alpaca_data.py  test_cache.py  test_universe.py
  test_fills.py     test_costs.py        test_sizing.py test_engine.py
  test_no_lookahead.py  test_parity.py   test_metrics.py
backtest_data/       # cache root — add to .gitignore, never commit
backtest_runs/       # run outputs — add to .gitignore
```

Add to `.gitignore`:
```
backtest_data/
backtest_runs/
```

Add a `backtest` entry to the existing `[project.optional-dependencies]` table in
`pyproject.toml` (do not touch the main dependency list or the other groups):
```toml
backtest = ["pyarrow>=15", "pandas>=2.2"]
```
(`pandas-market-calendars` is already a main dependency.)

---

## 3. Stage 1 — Data layer

### 3.1 Alpaca endpoints (free "Basic" plan)

All market data: `https://data.alpaca.markets`. Headers `APCA-API-KEY-ID`, `APCA-API-SECRET-KEY`.

| Use | Endpoint | Key params |
|---|---|---|
| Asset list | `GET https://paper-api.alpaca.markets/v2/assets` | `status=active` and separately `status=inactive`, `asset_class=us_equity` |
| Bars | `GET /v2/stocks/bars` | `symbols` (comma list), `timeframe`, `start`, `end`, `feed`, `adjustment`, `limit=10000`, `sort=asc`, `page_token` |

Rules:
- `feed=sip` for everything except the explicit IEX variant (§8, V9), which uses `feed=iex`.
- `adjustment=split` for all bars (VERIFY in a test call that the response honours it: pick a
  known split, e.g. NVDA 2024-06-10 10-for-1, and check prices before/after are continuous).
- Free plan: SIP queries must have `end` at least 15 minutes in the past. All backtest
  queries are historical, so this is always satisfied; still, the client MUST refuse any
  request with `end > now − 16 minutes`.
- Rate limit: 200 requests/minute. Implement a token bucket at **180/min**. On HTTP 429,
  honour `Retry-After` if present, else exponential backoff 1, 2, 4, 8, 16, 32 s, then fail
  loudly. Retry 5xx and network timeouts with the same backoff. Never retry 4xx other than 429.
- Pagination: loop while `next_page_token` is non-null. A test MUST cover a 3-page response.
- Timestamps in responses are RFC-3339 UTC. Convert with `zoneinfo.ZoneInfo("America/New_York")`.
- Bars are labelled by **start** time. A 5-min bar at 09:30 ET covers [09:30, 09:35).

### 3.2 Symbol universe (survivorship)

- Download both active and inactive assets. Keep `us_equity`, `tradable` irrelevant
  (historical), exchange in {NYSE, NASDAQ, ARCA, AMEX, BATS}.
- Exclude by symbol pattern: contains `.` or `/` (classes, warrants, units — VERIFY a sample),
  and names matching ETF/ETN/fund keywords are **kept** for the baseline (the paper did not
  exclude ETFs — VERIFY in the paper) but flagged with `is_etf` (heuristic: asset `name`
  contains "ETF", "Trust", "Fund", "iShares", "SPDR", "ProShares"). A variant can exclude them.
- Save `assets.parquet` with columns: `symbol, asset_id, name, exchange, status, is_etf`.
- **Survivorship check (required in the stage-1 report):** for 20 known delisted names
  (e.g. bankruptcies/acquisitions 2016–2022 — pick from public lists), record whether Alpaca
  returns daily bars for their trading lifetime. Report the hit rate. If < 80%, say so
  prominently: results will be biased upward.
- Ticker reuse: a symbol can belong to different companies over time. Key every cached series
  by `symbol` but store `asset_id` from the assets endpoint; flag symbols whose daily-bar
  history has a gap > 30 trading days followed by a price discontinuity > 50% (likely reuse)
  and exclude those days around the discontinuity. Report the count.

### 3.3 Daily bars

- Timeframe `1Day`, `feed=sip`, `adjustment=split`, range 2015-10-01 → latest complete day
  (extra history so ATR14/ADV14 exist from 2016-01-04).
- Batch 200 symbols per request.
- Storage: `backtest_data/daily/{year}.parquet`, columns
  `symbol, date, open, high, low, close, volume, vwap, trade_count` (prices as strings or
  decimal128(18,6) — MUST round-trip to `Decimal` exactly; add a test).

### 3.4 Pre-filter (computed from daily bars only — known before the open)

For each trading day `d` and symbol `s`, using daily bars with date `< d`:
- `atr14(s, d)` = Wilder ATR over the last 15 daily bars ending at `d−1`, computed **with the
  production function** `app.research.alt_orb.atr14` (needs objects with `.high .low .close`;
  wrap rows in a small dataclass). Note: production ATR is path-dependent on how many bars
  you pass; **always pass exactly the last 30 bars** (or fewer if unavailable, min 15) and
  document this. VERIFY with a test that passing 30 vs 45 bars changes the value only slightly.
- `adv14(s, d)` = mean daily volume over the 14 sessions ending `d−1`.
- `prior_close(s, d)` = close of `d−1`.

Pre-filter set `P(d)` = symbols with ≥ 15 prior daily bars, `adv14 ≥ 1,000,000`,
`atr14 > 0.50`, `prior_close > 4.00` (loose; the paper's price filter is applied on the
actual open in §5.2). These thresholds come from the paper (VERIFY exact values: price > $5,
14-day average volume ≥ 1M, ATR > $0.50).

Store `backtest_data/prefilter/{year}.parquet`: `date, symbol, atr14, adv14, prior_close`.

### 3.5 Opening 5-minute bars (needed for RVOL ranking + baseline)

RVOL for day `d` = (09:30–09:35 volume on `d`) / mean(09:30–09:35 volume on the previous 14
sessions). So the opening bar is needed for every symbol that could be ranked on `d` **and**
for the 14 sessions before.

- Fetch set for day `d`: `F(d) = ⋃ P(d') for d' in [d, d + 20 trading days]` (covers baselines).
- One request per (day, batch of 200 symbols): timeframe `5Min`, `start = d 09:30 ET`,
  `end = d 09:34:59 ET`. Each symbol returns at most one bar (labelled 09:30).
- Missing bar for a symbol that has a daily bar on `d` ⇒ store `volume = 0` (no trades in the
  window). Missing bar and no daily bar ⇒ not stored (symbol not trading).
- Storage: `backtest_data/opening5/{year}.parquet`:
  `date, symbol, open, high, low, close, volume`.
- Expected volume: ~2,000 trading days × ~10 requests/day ≈ 20k requests ≈ 2 hours at 180/min.
  The downloader MUST be resumable (§3.8).

Also fetch the same window with `timeframe=1Min` **only for symbols that end up in the top 20
on that day** (they are needed for exact OR high/low and the bullish/bearish test):
covered by §3.6 because the intraday download starts at 09:30.

### 3.6 Intraday 1-minute bars (only for ranked candidates)

- After §3.5, compute the daily top-N candidates per §5.2 with N = 40 (more than 20 so stage-3
  variants that change the ranking have data).
- For each day, fetch `1Min` bars 09:30:00 → 16:00:00 ET for those ≤ 40 symbols, plus `SPY`
  and `QQQ` every day (needed by variants).
- Storage: `backtest_data/minute/{year}/{date}.parquet`:
  `symbol, ts (UTC), open, high, low, close, volume, trade_count, vwap`.
- Expected: ~2,000 requests total.
- For variant V9 (IEX data), repeat §3.5 and §3.6 with `feed=iex` into
  `backtest_data/iex/...`. Optional; only after stage 2 passes.

### 3.7 Coverage report (end of stage 1 — STOP AND REPORT)

`python -m backtest.cli data-report` writes `backtest_runs/data_report.md` containing:
- date range, trading days, symbols per day in `P(d)` (min/median/max), total requests used;
- % of top-20 candidate-days with complete 1-min bars (no gap > 5 minutes between 09:30 and
  15:59 for symbols with ≥ 1M ADV);
- survivorship check result (§3.2) and ticker-reuse exclusions;
- split-adjustment spot check result (§3.1);
- 10 random candidate-days: print OR high/low/volume and compare by eye against a public chart
  (the human reviewer does this; the tool just prints them).

### 3.8 Cache and resume

- `backtest_data/manifest.json` records, per dataset and per date (or year for daily),
  `{"status": "complete", "requests": n, "fetched_at": iso}`.
- Downloads skip anything marked complete. Writes go to a temp file then atomic rename.
- `--force` re-downloads a given date range.

---

## 4. Shared definitions

### 4.1 Time

- Session open/close from `pandas_market_calendars.get_calendar("XNYS")`. Half days close at
  13:00 ET — the engine MUST use the per-day close, never a hardcoded 16:00.
- OR window: [open, open + 5 min). OR finalized at open + 5 min.
- A 1-min bar labelled `t` is observable at `t + 1 min`.

### 4.2 Production functions to reuse (read-only imports)

From `app.research.alt_orb`:
`atr14`, `opening_range`, `rvol`, `tick_round_down`, `entry_limit_price`, `stop_at_or_low`,
`stop_reference_price`, `is_range_valid`, `RULE_MANIFEST`.

From `app.research.orb_portfolio`:
`allocate`, `COST_RESERVE_PER_SHARE`, and the constants `RISK_PER_TRADE`, `MAX_PORTFOLIO_RISK`,
`MAX_SYMBOL_NOTIONAL`, `LIQUIDITY_CAP_PCT`.

The old `app.research.orb_replay` module (unmaintained, did not match production or the paper)
was removed on 2026-12-18; do not resurrect it.

Production sizing constants are module-level and not parameterizable. Therefore `sizing.py`
implements its own parameterized `allocate_params(params, ...)` and a **parity test** (§9)
proves that with production parameters it returns exactly what `orb_portfolio.allocate` returns
for 1,000 random inputs.

### 4.3 Configuration dataclasses (`backtest/config.py`)

All frozen dataclasses. Every field has a default equal to the **paper** ruleset; production
values live in a preset.

```python
@dataclass(frozen=True)
class CostModel:
    commission_per_share: Decimal = Decimal("0.0035")   # VERIFY paper's assumption
    commission_min_per_order: Decimal = Decimal("0.35")
    sec_fee_rate: Decimal = Decimal("0.0000278")        # on sell notional; rate varies by year — use one value, document it
    taf_per_share_sold: Decimal = Decimal("0.000166")
    taf_max_per_trade: Decimal = Decimal("8.30")
    slippage_ticks_entry: int = 1      # added to stop-entry / market fills
    slippage_ticks_exit: int = 1       # subtracted from stop / market exit fills
    slippage_bps_extra: Decimal = Decimal("0")  # optional proportional slippage

@dataclass(frozen=True)
class StrategyParams:
    # universe / ranking
    min_open_price: Decimal = Decimal("5")
    min_adv14: int = 1_000_000
    min_atr14: Decimal = Decimal("0.50")
    rvol_min: Decimal = Decimal("1.0")
    top_n: int = 20
    universe_mode: str = "full"            # "full" | "production_approx" (§8 V8)
    include_etf_floor: bool = False        # production appends SPY/QQQ (RVOL-exempt, real RVOL)
    exclude_etfs: bool = False
    # direction
    allow_long: bool = True
    allow_short: bool = True
    # entry
    entry_mode: str = "stop_at_or"         # "stop_at_or" | "production_confirm_limit"
    confirm_seconds: int = 60              # production only
    entry_ttl_seconds: int = 60            # production only
    retest_ttl_seconds: int = 600          # production only
    rs_filter: bool = False                # production relative-strength vs SPY
    rs_tolerance: Decimal = Decimal("0.005")
    range_filter: bool = False             # production is_range_valid (0.1% .. 3×ATR)
    dead_zone: tuple[str, str] | None = None   # e.g. ("10:00", "10:30")
    entry_cutoff_min_before_close: int = 0     # paper: entries allowed until close (VERIFY)
    # exits
    stop_mode: str = "atr_fraction"        # "atr_fraction" | "or_low"
    stop_atr_fraction: Decimal = Decimal("0.10")
    profit_target_r: Decimal | None = None # production: Decimal("2.0")
    breakeven_at_r: Decimal | None = None  # production intent: Decimal("1.0") (currently dead in prod)
    eod_exit_min_before_close: int = 0     # paper exits at the close; production 15
    # sizing
    risk_per_trade: Decimal = Decimal("0.01")
    max_leverage: Decimal = Decimal("4")
    max_portfolio_risk: Decimal | None = None      # production 0.02
    max_symbol_notional_pct: Decimal | None = None # production 0.10
    liquidity_cap_pct: Decimal | None = None       # production 0.01 of OR volume
    cost_reserve_per_share: Decimal = Decimal("0")  # production 0.01
    daily_loss_limit_usd: Decimal | None = None
    # data
    feed: str = "sip"

@dataclass(frozen=True)
class RunConfig:
    name: str
    start: date
    end: date
    initial_equity: Decimal = Decimal("100000")
    compounding: bool = True     # size off current equity (paper compounds — VERIFY)
    params: StrategyParams = StrategyParams()
    costs: CostModel = CostModel()
```

Presets (functions returning `RunConfig`): `paper()`, `production()`, and the stage-3
variants in `variants.py`. `production()` MUST be built from `RULE_MANIFEST` and
`orb_portfolio` constants, not retyped numbers, so it tracks the live code.

Each run writes `config.json` (all fields) and its SHA-256 next to the results.

---

## 5. Stage 2 — Engine

### 5.1 Day loop (`engine.py`)

For each trading day `d` in `[start, end]`:

1. Load `P(d)`, opening-5 bars for `d` and the prior 14 sessions, the day's 1-min bars.
2. Build candidates (§5.2). If none, record an empty day.
3. Simulate the day minute by minute (§5.3) over the union of candidates' 1-min bars.
4. Force-close all open positions at the EOD exit time (§5.5).
5. Update equity (realized P&L net of costs). Record the day.

Positions never carry overnight. Equity for sizing on day `d` = equity at end of `d−1`
(if `compounding`), else `initial_equity`.

### 5.2 Candidates and ranking (paper)

For each `s` in `P(d)` with an opening-5 bar on `d`:
- `or_open, or_high, or_low, or_close, or_volume` from the 09:30 5-min bar. (Cross-check: for
  ranked symbols, recompute from the five 1-min bars using `alt_orb.opening_range`; a test asserts
  they agree within 1 tick on high/low and exactly on volume for ≥ 99% of candidate-days; log
  the rest.)
- Apply `or_open > min_open_price`.
- `rvol = alt_orb.rvol(or_volume, baseline)` where `baseline` is the opening-5 volumes for the
  14 previous sessions (0 where stored as 0; `None` where the symbol was not trading ⇒ rvol None
  ⇒ excluded, exactly as production).
- Keep `rvol >= rvol_min`, sort by rvol desc then symbol asc, take `top_n`.
- Direction: `or_close > or_open` ⇒ long candidate; `<` ⇒ short candidate; `==` ⇒ skip.
  Drop per `allow_long` / `allow_short`.
- `atr = atr14(s, d)` from §3.4.

### 5.3 Entry simulation

Bars are processed in timestamp order starting with the bar labelled `open + 5 min`.
At most one entry per symbol per day for `stop_at_or` (paper). Production mode allows one
re-arm after a zero-fill TTL cancel (`session_rearm_count < 2`), matching `orb_entry.py`.

**Mode `stop_at_or` (paper):** a resting buy-stop at `or_high` (sell-stop at `or_low` for shorts),
active from OR finalization until the entry cutoff.
- Long triggers on the first bar with `high >= or_high + tick` (tick per `tick_round_down`
  rules: $0.01 ≥ $1, else $0.0001). VERIFY whether the paper uses `>` or `>=`; make it a
  constant and document.
- Fill price (long) = `max(or_high, bar.open)` + `slippage_ticks_entry × tick` (+ bps). The
  `bar.open` term models gapping through the stop.
- Shorts mirror: trigger on `low <= or_low − tick`, fill `min(or_low, bar.open)` − slippage.

**Mode `production_confirm_limit`:** implemented in `backtest/live_entry.py` (state machine)
and `engine._run_day_production` (concurrent book + live sizing); every rule cites its live
source there and is pinned by `tests/backtest/test_live_parity.py` /
`tests/backtest/test_live_entry.py`. Decisions at bar-start `T` use only bars with `ts < T`.
1. Ranking (`universe.build_candidates`): like `orb_or_collection._compute_ranked_candidates`,
   bearish/doji ORs keep their top-N slot (rejected at entry, `BEARISH_OR_DOJI`); names failing
   `is_range_valid` (`range_filter`) or without a tradable `entry_limit_price` are dropped
   before ranking.
2. Crossing (`orb_stream` detector): armed (last price `<= or_high`) and `high > or_high`, or
   not armed with `low <= or_high` and `close > or_high`. Not armed with the close back
   `<= or_high` but `high > or_high` is intra-bar ambiguous: counted, treated as no crossing.
   Re-armed after every bar whose close `<= or_high`. Crossings are ignored while a
   confirmation is pending or an entry is working/filled, and after the entry cutoff.
3. Confirmation (`_confirm_and_enter`, 60 s): price = **close of bar b+1** (the bar holding
   trigger + 60 s; conservative = latest instant), decision at the start of bar b+2.
   `<= or_high` ⇒ `CANDLE_CLOSE_REJECTED`. Counted ambiguous when b+1's open and close lie on
   different sides of `or_high`.
4. If `rs_filter`: reject when `(price/prior_close − 1) < (spy/spy_prior_close − 1) −
   rs_tolerance` (SPY close of bar b+1; SPY prior close = last daily close < d). Fails open on
   missing data like live.
5. `_check_entry_preconditions` (live function), then sizing at
   `max(submitted, _worst_entry_price(...))` = `entry_limit` for stocks, `last + (entry_limit −
   or_high)` floor for ETF market orders, on the concurrent book (open risk, gross/symbol
   notional, reserved cash, mark-to-market equity), then `compute_entry_size` (live function:
   one regime haircut = min(SPY<SMA200, VIXY stress) floored at 0.5), min quantity,
   max open positions.
6. Order: limit at `entry_limit` — never chases. TTL `entry_ttl_seconds` (60) or
   `retest_ttl_seconds` (600) when the confirmation price `> entry_limit`. Fills in the first
   bar `>= T` and `< T + TTL` with `low <= limit`, at `min(limit, open)`. ETF floor: market
   order at the next bar open + entry slippage. A zero-fill cancel re-arms once (2 attempts).
7. Exits: OTO stop at `stop_at_or_low(or_low)`; EOD at close − 15 min (no target, no
   breakeven, per RULE_MANIFEST).

Common entry gates (both modes): position not already taken for the symbol today; entry
time `<` close − `entry_cutoff_min_before_close`; outside `dead_zone` if set (evaluate on the
trigger bar time, ET); daily loss limit not hit (realized P&L of the day `<= −limit` ⇒ no new
entries); sizing returns quantity ≥ 1.

### 5.4 Exit simulation

Evaluate exits starting with the **bar after the entry bar**, plus the special same-bar rule:

- **Same-bar rule (conservative):** if the entry bar's range also reaches the stop
  (long: `bar.low <= stop`), assume the stop was hit in that bar after entry, exit at `stop`
  − exit slippage. Never assume a same-bar target hit.
- **Stop** (long): first bar with `low <= stop` ⇒ fill `min(stop, bar.open)` − exit slippage.
- **Target** (if `profit_target_r`): long target = production formula
  `tick_round_down(submitted_limit + R × (entry_limit − stop + cost_reserve))` in production mode;
  in paper mode `entry_fill + R × (entry_fill − stop)`. Fill on first bar with
  `high >= target` at `max(target, bar.open)` (limit — no slippage).
- **Stop and target in the same bar ⇒ stop wins** (conservative). Record a counter of how often
  this ambiguity occurs; report it.
- **Breakeven** (if `breakeven_at_r`): once a bar's `high >= entry + k×(entry − stop)`, from the
  *next* bar onward the stop becomes `tick_round_down(entry)` (long). Production evaluates on the
  bid every 30 s; one-minute bars are an approximation — document.
- Shorts mirror all of the above.

Stop price for `atr_fraction` mode is computed from the **actual fill**:
`fill − stop_atr_fraction × atr` (long), rounded down to tick (shorts: up). For `or_low` mode:
`alt_orb.stop_at_or_low(or_low)` (long only).

### 5.5 End of day

EOD exit time = close − `eod_exit_min_before_close`. All open positions exit at the **open of
the bar labelled at that time** − exit slippage. If `eod_exit_min_before_close == 0`, exit at
the **close of the last regular bar** (15:59 bar, or 12:59 on half days) − exit slippage.
(The paper exits at the close — VERIFY whether it assumes the closing auction price.)
Missing bars ⇒ use the last available bar's close and flag the trade `EOD_DATA_GAP`.

### 5.6 Sizing (`sizing.py`)

`allocate_params(params, equity, cash_free, open_risk_usd, symbol_used_usd, gross_used_usd,
worst_entry_price, stop_price, or_volume) -> (qty:int, binding:str)`:

- `rshare = |worst_entry − stop| + cost_reserve_per_share`; if `rshare <= 0` ⇒ 0.
- `q_trade = floor(risk_per_trade × equity / rshare)`
- `q_gross = floor((max_leverage × equity − gross_used_usd) / worst_entry)`
- if set: `q_portfolio = floor((max_portfolio_risk × equity − open_risk_usd) / rshare)`
- if set: `q_symbol = floor((max_symbol_notional_pct × equity − symbol_used_usd) / worst_entry)`
- if set: `q_liquidity = floor(liquidity_cap_pct × or_volume)`
- `q_cash` only when `max_leverage == 1`: `floor(cash_free / (worst_entry + cost_reserve))`
- result = `max(0, min(all active constraints))`; binding = name of the min.

Paper mode worst entry = `or_high` (long) / `or_low` (short); recompute risk from the actual
fill for the trade log but **do not resize after fill** (VERIFY the paper's convention).
Production mode worst entry = `entry_limit` (what production does, even on chases).

Shorts use `|entry − stop|` and notional `entry × qty` toward gross.

### 5.7 Trade log

One row per trade, written to `backtest_runs/<run>/trades.csv`:
`date, symbol, side, rvol, rvol_rank, atr14, or_open, or_high, or_low, or_volume,
signal_time, entry_time, entry_price, qty, stop_initial, target, exit_time, exit_price,
exit_reason (STOP|TARGET|BREAKEVEN|EOD|EOD_DATA_GAP), gross_pnl, commission, fees,
slippage_cost, net_pnl, r_multiple (net_pnl / (qty × initial risk per share)),
binding_constraint, same_bar_ambiguity (bool), equity_before`.

Also `rejections.csv`: `date, symbol, time, reason` for every candidate that did not trade.

---

## 6. Costs (`costs.py`)

- Commission per order = `max(commission_min_per_order, commission_per_share × qty)`;
  charged on entry and on exit.
- Sells (long exits, short entries) pay SEC fee `sec_fee_rate × notional` and FINRA TAF
  `min(taf_per_share_sold × qty, taf_max_per_trade)`.
- Slippage is applied to prices in the fill model (§5.3–5.5), and **also** reported as a
  dollar figure per trade (`slippage_cost`) so the report can show its total.
- Known optimism to state in every report: limit-order fills assume no queue position and no
  adverse selection; stop fills assume liquidity at the bar open on gaps; no borrow cost or
  availability check for shorts; no halts/LULD modelling.
- Required sensitivity grid in stage 2: slippage ticks {0, 1, 2, 3} × commission
  {0 (Alpaca), paper value}. Report net expectancy for each cell.

---

## 7. Stage 2 — Paper reproduction

### 7.1 Paper facts table (fill in BEFORE running — VERIFY each from the PDF)

Source: Zarattini, Barbon, Aziz (2024), "A Profitable Day Trading Strategy For The U.S. Equity
Market", SSRN 4729284. The implementer MUST read the paper and fill this table in
`docs/backtest-paper-facts.md`, quoting the page/section for each value. Values below are the
current understanding and may be wrong.

| Fact | Current understanding | Verified value + page |
|---|---|---|
| Sample period | 2016 – early 2023 | |
| Universe filters | open > $5, 14-day avg volume ≥ 1M, ATR14 > $0.50 | |
| RVOL definition | first-5-min volume / 14-day avg of first-5-min volume | |
| Selection | top 20 by RVOL with RVOL ≥ 1 | |
| Direction | long if first 5-min candle bullish, short if bearish, none if doji | |
| Entry | stop order at OR high (long) / OR low (short) | |
| Stop | 10% of ATR14 from entry | |
| Risk per trade | 1% of capital | |
| Leverage cap | 4× | |
| Exit | end of day (no target) | |
| Costs | $0.0035/share commission? slippage? | |
| Reported results | Sharpe ≈ 2.8, hit ratio ≈ 48%, avg ≈ +0.08R/trade (from audit — VERIFY), total return, max drawdown | |
| Breakdown by RVOL / ORB timeframe | (tables in paper) | |

If any verified value differs from `StrategyParams` defaults, change the `paper()` preset
(not the defaults' meaning) and note it.

### 7.2 Runs

1. `paper` over the paper's sample period, costs as in the paper.
2. Same with the sensitivity grid (§6).
3. `paper` over the full available period (to latest).

### 7.3 "Roughly comparable" — acceptance bands

Compare run 1 to the verified paper figures:
- hit ratio within ±5 percentage points;
- average R per trade within ±0.04R, same sign;
- annualized Sharpe within ±40% of the paper's value (e.g. 1.7–3.9 if paper is 2.8);
- equity curve shape: same sign of return in ≥ 5 of the sample's calendar years.

If outside the bands: **do not proceed to stage 3**. Investigate in this order and report
findings: (a) look-ahead or timestamp bugs (re-run `test_no_lookahead`), (b) universe size per
day vs the paper, (c) RVOL baseline missing-day handling, (d) fill/trigger inequality
(`>` vs `>=`), (e) costs, (f) survivorship gap. A documented, explained mismatch is an
acceptable outcome; an unexplained one is not.

### 7.4 Stage-2 report (STOP AND REPORT)

`backtest_runs/<run>/report.md`: config hash, period, metrics table (§10), yearly table,
monthly returns heatmap as a table, R-multiple histogram (text buckets), exit-reason counts,
binding-constraint counts, same-bar ambiguity count, comparison vs paper facts, sensitivity
grid, list of known optimisms (§6).

---

## 8. Stage 3 — Production variants (ablation)

### 8.1 Split

- **In-sample (IS):** 2016-01-01 → 2021-12-31.
- **Out-of-sample (OOS):** 2022-01-01 → 2023-12-31.
- **Final holdout:** 2024-01-01 → latest. Run **once**, at the very end, on the final chosen
  configuration only. Record the date it was run. Never tune after seeing it.

### 8.2 Variants — apply ONE at a time on top of the paper baseline

| ID | Change (production behaviour) | Params |
|---|---|---|
| V1 | Long only | `allow_short=False` |
| V2 | Stop at OR low instead of 0.10×ATR | `stop_mode="or_low"` (requires V1; run as V1+V2 and compare to V1) |
| V3 | 2R profit target | `profit_target_r=2.0` |
| V4 | Breakeven at 1R | `breakeven_at_r=1.0` |
| V5 | Production sizing: 0.25% risk, 1× leverage, 2% portfolio risk, 10% symbol cap, 1% liquidity cap, $0.01 reserve | values from `orb_portfolio` constants |
| V6 | Production entry: 60 s confirm + limit at `entry_limit` + chase + TTLs | `entry_mode="production_confirm_limit"` (long only ⇒ compare to V1) |
| V7 | Relative-strength filter vs SPY | `rs_filter=True` |
| V8 | Range filter (0.1% … 3×ATR) | `range_filter=True` |
| V9 | IEX data instead of SIP for OR, RVOL, ATR | `feed="iex"` (needs §3.6 IEX download) |
| V10 | Entry cutoff close−30, EOD exit close−15 | `entry_cutoff_min_before_close=30, eod_exit_min_before_close=15` |
| V11 | Dead zone 10:00–10:30 | `dead_zone=("10:00","10:30")` |
| V12 | ETF floor SPY/QQQ | `include_etf_floor=True` |
| V13 | Production-like small universe (top 30 by dollar ADV + gap names) | `universe_mode="production_approx"`; document the approximation — the live TradingView scan cannot be reproduced historically |
| PROD | All production behaviours together | `production()` preset |

Also run PROD with V9 off/on to isolate the data effect.

### 8.3 Keep/reject rule

A variant is **kept** only if, versus its comparison baseline, on **OOS**:
- net expectancy per trade (R) improves, **and**
- Sharpe does not fall, **and**
- the improvement has the same sign on IS.

Then build the final configuration by adding kept variants cumulatively in the order of their
OOS improvement, re-checking OOS after each addition. Limit: at most 13 variants tested — no
new variants may be invented after looking at OOS results without logging it in the report as
a post-hoc test.

### 8.4 Stage-3 report (STOP AND REPORT)

Table: `variant | comparison baseline | IS trades | IS R/trade | IS Sharpe | OOS trades |
OOS R/trade | OOS Sharpe | OOS max DD | decision`. Then the cumulative build table, then the
single final-holdout result with its run date.

---

## 9. Required tests

| File | Must cover |
|---|---|
| `test_alpaca_data.py` | pagination (3 pages), 429 with and without Retry-After, 5xx retry, 4xx no-retry, refuses `end > now−16min`, rate limiter never exceeds 180 in any 60 s window (fake clock). Use `httpx.MockTransport`; no real network in tests. |
| `test_cache.py` | Decimal round-trip exact; manifest resume skips completed dates; atomic write (no partial file on exception). |
| `test_calendar.py` | half day close 13:00 (e.g. 2023-11-24); DST transition dates give 09:30 ET open in UTC correctly. |
| `test_universe.py` | pre-filter uses only bars dated `< d`; rvol None when any baseline day missing; ranking tie-break deterministic; doji excluded. |
| `test_fills.py` | stop-entry fill at level; gap-through fills at open; same-bar stop rule; stop-and-target same bar ⇒ stop; limit fill only within TTL; shorts mirror; EOD exit uses per-day close (half day). Hand-computed fixtures — write the expected numbers in the test, not computed by the code under test. |
| `test_costs.py` | commission minimum; SEC fee only on sells; TAF cap. |
| `test_sizing.py` | each constraint binds in a constructed case; leverage cap with 20 concurrent positions. |
| `test_parity.py` | `allocate_params(production params)` == `orb_portfolio.allocate` on 1,000 seeded random inputs; `production()` preset values equal `RULE_MANIFEST` / `orb_portfolio` constants. |
| `test_no_lookahead.py` | (1) shuffle/perturb all bars after time T on a day ⇒ every decision and fill before T is identical; (2) perturb day `d+1` data ⇒ day `d` results identical; (3) truncating the minute file at T then running ⇒ same trades before T. |
| `test_engine.py` | 3-day synthetic dataset with known answer (one long winner to EOD, one stopped short, one no-trade day) ⇒ exact trade log; determinism (two runs, identical CSV bytes). |
| `test_metrics.py` | Sharpe/drawdown/CAGR on a hand-made equity series. |

---

## 10. Metrics (`metrics.py`)

Daily returns = day net P&L / equity at start of day. Report:
trades, trades/day, hit ratio, average win R, average loss R, expectancy R/trade,
profit factor, total return, CAGR, annualized volatility (√252), Sharpe (rf = 0, state it),
Sortino, max drawdown (% and duration in days), worst day, best day, % of days traded,
long vs short split, by-year table, by-RVOL-rank bucket (1–5, 6–10, 11–20), exposure
(average gross notional / equity), turnover, total commissions, fees, slippage.

Also a **capacity note**: median of `qty / or_volume` and the 95th percentile; flag if > 1%.

---

## 11. CLI (`backtest/cli.py`)

```
python -m backtest.cli download --start 2016-01-01 --end 2025-12-31 [--feed sip|iex] [--force]
python -m backtest.cli data-report
python -m backtest.cli run --preset paper --start 2016-01-01 --end 2023-02-28 [--name NAME]
python -m backtest.cli sweep-costs --preset paper --start ... --end ...
python -m backtest.cli ablation --split is|oos
python -m backtest.cli holdout --config backtest_runs/<run>/config.json   # refuses to run twice
```

`holdout` writes `backtest_runs/HOLDOUT_USED` with timestamp and config hash and refuses to run
again if it exists.

---

## 12. Milestones for the implementer (in order)

1. Scaffolding, config dataclasses, `.gitignore`, optional deps. Tests for config hashing.
2. `alpaca_data.py` + tests (no network). Then one manual smoke call (needs keys) for one
   symbol/day — paste the response shape into the PR description.
3. `cache.py`, `calendar.py` + tests.
4. `download.py`: assets → daily → prefilter → opening5 → candidates → minute. Run for one
   month first, check `data-report`, then the full range.
5. **STOP AND REPORT (stage 1).**
6. `costs.py`, `sizing.py` (+ parity), `fills.py` + tests.
7. `universe.py`, `engine.py` + no-lookahead and synthetic engine tests.
8. `metrics.py`, `report.py`, CLI `run` / `sweep-costs`.
9. Fill the paper facts table. Run stage-2 runs.
10. **STOP AND REPORT (stage 2).**
11. `variants.py`, `ablation`, IEX download (V9).
12. **STOP AND REPORT (stage 3)**, then `holdout` once, after human sign-off.

---

## 13. Known limitations to state in every report

- Simulated from 1-minute bars (`BAR_MODELED`); intrabar order of high/low is unknown and
  resolved conservatively.
- Survivorship coverage as measured in §3.2.
- No order-book, queue, halt, LULD, short-borrow, or market-impact modelling.
- Production entry is approximated at 1-minute resolution (the live system confirms on a
  single last trade 60 s after a trade crosses the OR high); intra-bar ambiguous crossings
  and confirmations are counted in `entry_diagnostics.json`.
- Production's live universe comes from a TradingView pre-market scan that cannot be
  reproduced historically (V13 is an approximation).
- Past performance does not establish future edge; published intraday edges tend to decay.
