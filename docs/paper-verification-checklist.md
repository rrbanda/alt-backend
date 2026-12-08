# Paper verification checklist — data pass

The data pass (SIP daily bars, IEX-only relative volume, full-market liquidity cap,
last-trade confirmation, request budget, stream slots, 5-minute REST opening range)
passes the unit suite, ruff and mypy. Unit tests mock the database and Alpaca, so the
items below have **not** been checked against real systems. Work through them before
trusting paper results.

| # | Check | When | Pass condition |
|---|-------|------|----------------|
| 1 | Migrations 0076 and 0077 apply | Before deploy | `alembic_version` = `0077_orb_liquidity_volume`, new table and column exist |
| 2a | SIP history accepted | First paper morning, pre-market | No `daily_bars_sip_refused` line |
| 2b | Baseline request count | First paper morning, pre-market | `or_baseline_fetched ... requests=` about 16 on a cold cache |
| 2c | Every candidate streamed | First paper morning, 09:35 ET | No `candidates_not_streamed` line |
| 3 | Latest-trade response format | Before or on the first morning | Response has `trade.p` and `trade.t` |

---

## 1. Run migrations 0076 and 0077 against a database

No `TEST_DATABASE_URL` was available when this work was done, so neither migration
has been applied to a real PostgreSQL instance.

- `0076_orb_controls` creates the single-row `orb_controls` table (kill switch) and
  grants it to `alt_paper_executor`, `alt_paper_control` and `alt_paper_reader` when
  those roles exist.
- `0077_orb_liquidity_volume` adds the nullable `liquidity_volume` bigint column to
  `orb_opening_ranges`.

Against a throwaway database (the name must end in `_test`):

```bash
export DATABASE_URL=postgresql+asyncpg://ci:ci@localhost:5432/backend_test
alembic upgrade head
alembic downgrade 0075_orb_signals_index   # both downgrades work
alembic upgrade head                       # and re-apply cleanly

psql "postgresql://ci:ci@localhost:5432/backend_test" -XAt <<'SQL'
SELECT version_num FROM alembic_version;                       -- 0077_orb_liquidity_volume
SELECT id, entries_halted, flatten_requested FROM orb_controls; -- global|f|f
SELECT data_type, is_nullable FROM information_schema.columns
 WHERE table_name = 'orb_opening_ranges' AND column_name = 'liquidity_volume'; -- bigint|YES
SQL
```

Then run the database-backed tests:

```bash
export TEST_DATABASE_URL=postgresql+asyncpg://ci:ci@localhost:5432/backend_test
python -m pytest tests/surface/ -v
```

On the paper deployment, the `api-setup-db` init container applies migrations. It
expects `0077_orb_liquidity_volume`, set in `ops/portable/setup_db.py` and
`kube/apply.sh`. If it exits with `UNEXPECTED_SCHEMA`, see runbook section 5. After
deploy, confirm the worker role can read the kill switch. This should print nothing:

```bash
podman logs orb-worker-orb-worker 2>&1 | grep "kill_switch_read_failed" | tail -5
```

A kill switch that cannot be read **fails closed**: entries are blocked for the whole
session. A missing table or grant therefore shows up as a day with no trades.

## 2. First paper morning: three log lines

```bash
podman logs orb-worker-orb-worker 2>&1 \
  | grep -E "daily_bars_sip_refused|or_baseline_fetched|candidates_not_streamed|alpaca_bars_rate_limited"
```

### 2a. `daily_bars_sip_refused` — should not appear

Daily bars for ATR14, 20-day average volume, prior close and gap are requested from
the SIP feed with `adjustment=split`. On the free plan, Alpaca serves historical SIP
when the query ends more than 15 minutes ago; the request ends at the prior session,
so it should be allowed.

If the line appears, Alpaca refused SIP (401, 403 or 422) and the worker fell back to
IEX daily bars. Trading continues, but IEX volume is only a few percent of the market,
so:

- average-volume filters reject most of the universe, and
- the IEX share used for the liquidity cap becomes about 1.0, which brings back the
  old over-tight cap.

To fix, check the Alpaca data subscription. To accept IEX knowingly, set
`ALTOGUARDA_ORB_DAILY_BARS_FEED=iex`.

### 2b. `or_baseline_fetched ... requests=N` — about 16 on a cold morning

The 14-session relative-volume baseline is fetched one weekday at a time, up to 100
symbols per request, and cached in the database. On a cold cache, expect about 16
requests (14 sessions plus holidays). On later mornings only the newest day is
missing, so expect 1 or 2.

- Much higher than 20 means the cache is not being written. Look for
  `or_baseline_cache_write_error`.
- Any `alpaca_bars_rate_limited` lines mean the 180-per-minute client limit
  (`ALTOGUARDA_ALPACA_DATA_RPM`) is not holding. Lower it or check whether another
  process shares the API key.

### 2c. `candidates_not_streamed` — should never appear

The universe is trimmed to the 30-symbol stream cap before streaming starts: QQQ and
SPY take two reserved slots and stocks fill the remaining 28. This line is an error
saying a frozen candidate is not on the stream and can never trigger. If it appears,
compare it with `universe_trimmed_to_stream_cap` and the stream subscription lines,
and report it as a bug.

## 3. Confirm the latest-trade response format

Breakout confirmation and the limit/retest check now use the last trade from
`GET /v2/stocks/{symbol}/trades/latest?feed=iex`. The code reads the `trade` object
and needs:

- `p` — price, greater than 0
- `t` — RFC 3339 timestamp, possibly with nanoseconds, under 60 seconds old

If the format differs or the call fails, **every signal is rejected** as
`LAST_TRADE_UNAVAILABLE` (at confirmation) or `INVALID_QUOTE` (at signal time). If a
paper day ends with breakouts but no entries, check this first:

```bash
podman logs orb-worker-orb-worker 2>&1 | grep -cE "LAST_TRADE_UNAVAILABLE|INVALID_QUOTE"
```

To check the format directly during market hours (keys come from the environment;
never paste them into files):

```bash
curl -s -H "APCA-API-KEY-ID: $ALPACA_KEY_ID" -H "APCA-API-SECRET-KEY: $ALPACA_SECRET_KEY" \
  "https://data.alpaca.markets/v2/stocks/AAPL/trades/latest?feed=iex"
# expected shape: {"symbol":"AAPL","trade":{"t":"2026-12-08T14:40:01.123456789Z","p":231.5,"s":100,...}}
```

Outside market hours the trade will be older than 60 seconds, so rejections then are
expected and not a format problem.

## Known gap: IBKR adapter

`app/brokers/ibkr_gateway.py` was not updated for the new `adjustment` argument to
`get_bars` or the new `get_latest_trade` method. ALT-ORB-01 runs only on Alpaca Paper
and does not use the IBKR adapter, so this has no effect today. Update it before ever
pointing the ORB worker at IBKR.
