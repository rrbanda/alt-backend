# Backtest ↔ intelligence bridge (variants)

This lets you compare candidate-selection policies on the same deterministic,
BAR_MODELED engine (`backtest/engine.py`). Fills, exits, sizing and costs are
identical across arms; **only the traded symbols differ**.

Code: `backtest/features.py` (point-in-time feature sources), `backtest/variants.py`
(variants, statistics, report), and `backtest/cli.py` (`download-premarket`, `variants`).
Tests: `tests/backtest/test_variants.py`, which uses tiny parquet fixtures and no network.

## Design

```
FeatureSource.features_for(d, symbols)  -- only data known at known_at(d)
   ├── PremarketFeatureSource  premarket/{year}.parquet + prefilter (known 09:25 ET)
   │     premarket_change_pct, premarket_volume, premarket_volume_adv, prior_close, adv14
   ├── AltAgiFeatureSource     GET {agi}/v1/intelligence?known_at=<d 09:35 ET>&typed_output_type=CatalystAssessment
   │     catalyst_status, catalyst_category   (optional; absent before --agi-from)
   └── CompositeFeatureSource / StaticFeatureSource (tests)

Variant(universe="paper"|"worker_current", filters=[...])
   └── make_candidate_fn → engine.run_backtest(cfg, out, candidate_fn=...)
```

* **Point-in-time rules.**
  * Premarket summaries use only 5-minute bars that *close* by 09:25 ET. The 09:20
    bar is the last one; the 09:25 bar is excluded.
  * Prefilter values (ATR, ADV, prior close) use daily bars dated before `d`.
  * The alt-agi source sends `known_at`. It also re-checks every record client-side:
    `recorded_at` (server-assigned) <= known_at, `as_of` <= known_at, and
    `valid_until` > known_at, so a server that ignores `known_at` cannot leak future
    records. For history, it sends `exclude_expired=false&exclude_superseded=false`
    and applies supersession locally: the latest `recorded_at` at or before
    known_at wins.
  * Days before `--agi-from` return no features and make no request, so the absence
    is not read as a signal. Responses are cached per day in `<run>/agi_cache/` so
    reruns are reproducible offline. Transient errors are not cached.
* **Variants** (the first variant listed is the comparison reference):
  * `baseline` uses the paper's universe: top 20 by 09:30–09:35 RVOL over every eligible symbol.
  * `worker_current` uses the live worker's 09:25 universe, reconstructed. It takes
    up to 20 gappers (>= 2% premarket change, by gap) and fills to 28 stock slots by
    dollar ADV, adds SPY/QQQ, then takes the RVOL top 20 *inside* that set.
  * `baseline_no_conflicting_catalyst`: alt-agi `CONFLICTING` is vetoed; absent passes.
  * `baseline_confirmed_catalyst`: keeps only `CONFIRMED` catalysts; absent fails.
  * `baseline_pm_gap_up`: keeps only names with premarket change > 0.
  * Filters veto inside the frozen top 20 and do not refill it, like the live gate.
  * To add a variant, add a `Variant(...)` to `builtin_variants()`. A filter is any
    `(features, symbol) -> bool`.
* **Costs.**
  * The preset commission still applies. The paper models commission only.
  * `CostModel.slippage_per_share` (new, default 0 so parity runs are unchanged)
    adds a flat adverse $/share per side to both fills. The `variants` CLI defaults
    it to **0.01**; try 0.02.
  * Preset tick slippage (1 tick per side) still applies unless you pass
    `--slippage-ticks 0`.
* **Report.** Each arm gets trades, average R, σ(R), win rate, Sharpe (daily, rf=0),
  max drawdown, return, and Δ average R versus the first arm with a Welch
  (normal-approximation) p-value. The report also includes a significance section:
  * Trades per arm to detect a 0.05R difference at two-sided α=5% and 80% power is
    n = 2(1.96+0.84)²σ²/δ². That is ≈1,570 (≈1,600) at σ(R)=0.5, and it is also
    computed at the observed pooled σ.
  * Hold-to-close ORB R typically has σ well above 0.5. Expect to need several
    thousand trades per arm, which means years of data.

## Running it

```bash
# 0. Stage-1 data (assets, daily, prefilter, opening5, minute top-40), if not cached
python -m backtest.cli download --start 2024-01-02 --end 2024-12-31

# 1. Premarket summaries (~ceil(N/100) req/day ≈ 20/day ≈ 28 min/year at 180 rpm)
#    plus 1-min bars for reconstructed worker universes that the RVOL top-40 cache lacks
python -m backtest.cli download-premarket --start 2024-01-02 --end 2024-12-31

# 2. Run the arms
python -m backtest.cli variants --start 2024-01-02 --end 2024-12-31 \
    --variants baseline,worker_current,baseline_pm_gap_up \
    --slippage-per-share 0.01          # long-only by default; --allow-short for the paper

# 3. With alt-agi point-in-time intelligence (optional)
ALT_AGI_API_TOKEN=... python -m backtest.cli variants --start 2026-11-01 --end 2026-12-15 \
    --variants baseline,baseline_no_conflicting_catalyst \
    --agi-url http://alt-agi:8090 --agi-from 2026-11-01
```

Output goes to `backtest_runs/<name>/`. Each arm has a directory with
`trades.csv`, `rejections.csv` and `config.json`. The run also writes
`variants.md` and `variants.json`. Credentials (`APCA_API_KEY_ID` /
`APCA_API_SECRET_KEY` for downloads, `ALT_AGI_API_TOKEN`) come from the environment
only. Run downloads outside market hours: the backtest key shares Alpaca's
200-requests-per-minute budget if it is the live worker's key.

## Known limitations

* The worker's TradingView scan, its 6-per-sector cap and the alt-agi tier-1 catalyst
  ranking cannot be replayed. `worker_current` is an Alpaca-premarket-bar
  approximation of the 09:25 universe.
* The `opening5` cache comes from `--feed sip` by default. To estimate how IEX-RVOL
  ranking (the live worker's feed) differs from SIP-RVOL ranking, download a second
  data dir with `--feed iex` and compare the selected sets.
* Arms share days and symbols, so they are positively correlated. The independent
  Welch test is conservative for the difference.
* Price thresholds (the `$5` prefilter, `worker_current` price floor and the paper
  universe's `min_open_price`) use **unadjusted** prices. The download fetches a
  second, close-only `daily_raw/` set (`adjustment=raw`, one cheap pass per year);
  the prefilter stores `prior_close_raw`, and split-adjusted opens are scaled by
  `prior_close_raw / prior_close` (the future split factor — a unit conversion, no
  price look-ahead). Without it, a $2 stock that later reverse-split 1:10 shows as
  $20 and passes the floor. Ratios (gap %, RVOL), ATR and dollar ADV stay on adjusted
  data, where splits cancel out. Residual: on a split's effective day the prior-day
  factor is off by that split's ratio. Existing data dirs: run the download once
  more (fetches `daily_raw`), then `--refresh-prefilter` (no network). Without
  `daily_raw` the prefilter logs a warning and falls back to adjusted closes.
* alt-agi intelligence is fetched with offset pagination (200 per page). Days whose
  fetch fails are not cached and are listed as `agi_unavailable_days` in
  `variants.json` / a warning in `variants.md`; the `variants` command exits 1 when
  catalyst arms ran with unavailable days, and refuses to run catalyst arms without
  `--agi-url`.
* A download batch that fails leaves its day (or year, for daily bars) unmarked in
  the manifest, so the next run retries it instead of treating missing symbols as
  "no data".
