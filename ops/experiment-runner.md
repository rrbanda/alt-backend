# Experiment runner (alt-agi experiment loop, runner + promoter side)

Agent-proposed strategy experiments are queued in alt-agi, run here as deterministic
backtests, evaluated by alt-agi against pre-registered thresholds (primary window, then a
non-overlapping replication window), and a passing experiment ends as an **open PR** on
this repo. Nothing is merged or applied to the worker automatically. Contract:
alt-agi `experiment-loop-contract` v1 + v1.1 + v1.2 + v1.3 + v1.4.

| Piece | File |
|---|---|
| Parameter catalog (allowlist, bounds, `not_backtestable`, promotion map) | `backtest/experiment_catalog/` |
| Runner (catalog publish, claim, baseline/variant, pinned replications, result/failure) | `backtest/experiment_runner/` (package) |
| Posted per-arm metrics + daily series (inside the engine digest) | `backtest/experiment_metrics.py` |
| Promoter (PRs for PROMOTABLE experiments, PR-state sync) | `backtest/experiment_promoter.py` |
| Engine code digest (contract v1.4) | `backtest/engine_digest.py` |
| Nightly wrapper (runs from the pinned worktree) | `ops/experiment-nightly.sh` |
| launchd job (bootstrap + plist), installed and loaded by every deploy | rrbanda/alt-infra `host/experiment-runner/`, `releases/host-jobs.yml` |

## Principals (alt-agi `ALT_AGI_API_TOKENS`)

Add two entries through the vault (do not hand-edit deployed env files):

```json
{"name": "experiment-runner",   "token_sha256": "<sha256 of token>", "scopes": ["write"]},
{"name": "experiment-promoter", "token_sha256": "<sha256 of token>", "scopes": ["write"]}
```

Proposed vault vars: `vault_alt_agi_token_experiment_runner` and
`vault_alt_agi_token_experiment_promoter` (plaintext for this host's env file; the
alt-agi side stores only the sha256). Neither is an agent principal or a deterministic
producer; neither needs an `environments` list.

## Host setup (the Mac that holds `backtest_data/`)

`~/.config/alt-backend/experiment-runner.env` (chmod 600; never commit, never log):

```sh
ALT_AGI_API_URL=http://localhost:8090
ALT_AGI_EXPERIMENT_RUNNER_TOKEN=...      # experiment-runner plaintext
ALT_AGI_EXPERIMENT_PROMOTER_TOKEN=...    # experiment-promoter plaintext
BACKTEST_DATA_DIR=/Users/<you>/workspace/alt-backend/backtest_data   # read-only cache
# account scale: live paper equity, read-only, from the api pod (never Alpaca directly)
ALTOGUARDA_API_URL=http://127.0.0.1:18849   # api pod hostPort (alt-infra kube/services.yaml)
ALTOGUARDA_API_READER_KEY=...               # = vault_agent_api_key (AGENT_API_KEY on the pods)
# defaults: BACKTEST_RUNS_DIR=<runner worktree>/backtest_runs/experiments,
# runner worktree ~/.altoguarda/experiment-runner/alt-backend, venv next to it
# drift monitor (read-only DB DSN; see "Backtest-vs-live drift monitor")
# ALTOGUARDA_DRIFT_DATABASE_URL=postgresql://alt_paper_reader:...@127.0.0.1:<port>/observer
# optional third step: alt-agi's issue filer
# ALT_AGI_FILE_AGENT_ISSUES=/Users/<you>/alt-agi/scripts/file_agent_issues.py
```

`gh` must be authenticated (`gh auth status`) with push + PR rights on
`rrbanda/alt-backend` for the promoter.

The nightly job is installed by the deploy: rrbanda/alt-infra converges the
`com.altoguarda.experiment-runner` LaunchAgent and its bootstrap from `host/experiment-runner/`
(toggle with `experiment_runner.enabled` in its `releases/host-jobs.yml`).

launchd never runs a script from the main working copy. The installed bootstrap
(`~/.altoguarda/experiment-runner/bin/experiment-bootstrap.sh`) only refreshes the pinned
runner worktree (`git fetch` + `git checkout --detach origin/main`, created from the main
clone's object store if missing) and then `exec`s `ops/experiment-nightly.sh` **from that
pinned tree**, so the nightly logic is always the merged origin/main version.

launchd fires at 20:05 **local** time; this Mac runs on US/Eastern. To disable it, set
`experiment_runner.enabled: false` in alt-infra and deploy.

## Pinned engine checkout

Results must be reproducible from `engine_ref` alone, so the runner never benchmarks a
working copy. `ops/experiment-nightly.sh` keeps a **dedicated worktree**
(`EXPERIMENT_RUNNER_DIR`, default `~/.altoguarda/experiment-runner/alt-backend`):

- missing → `git worktree add --detach` from the main clone's object store
  (`ALT_BACKEND_REPO_DIR`; its working tree is never read or modified);
- present → `git fetch origin && git checkout --detach origin/main &&
  git clean -fdx -e backtest_runs -e .venv`;
- refuses (exit 2, nothing claimed) unless `git status --porcelain` is empty and
  HEAD == origin/main. The Python env lives outside the tree (`$STATE_DIR/venv`,
  `uv pip install -e`), so no `uv.lock`/`.venv` appears in `git status`.

The runner re-checks the same conditions (`pinned_engine_ref`) before publishing the
catalog or claiming, and posts `engine_ref` = the full 40-hex sha (never `-dirty`) for
provenance only.

### `engine_digest` (contract v1.4)

origin/main moves almost daily, so `engine_ref` cannot be the replication / cache key.
Every runner-result also carries `engine_digest` (64 hex, `backtest/engine_digest.py`):
sha256 over sorted `"<repo-relative path>\0<sha256(file)>\n"` lines for every repo-local
module reachable from the engine entry points (`backtest.engine`, `backtest.universe`,
`backtest.experiment_catalog`, `backtest.experiment_metrics`, `backtest.metrics`,
`backtest.calendar`) — backtest/ modules and the app/ modules they import,
plus the parent package `__init__.py` files — followed by `uv.lock` (or `absent`), a
fingerprint of the interpreter's installed distributions (`name==version` + Python
major.minor; the lockfile is not tracked) and the data digest (or `none`).

Data digest: sha256 over `manifest.json` plus `"<relative path>\0<fingerprint>\n"` for
every other file under `BACKTEST_DATA_DIR` (sorted; `*.tmp` and dot files skipped), where
fingerprint = sha256(size + first 64 KiB + last 64 KiB). For parquet the tail holds the
footer (schema, row-group row counts, column statistics), so a rewrite that adds rows
changes it even at equal size; the whole ~1.2 GB / ~1.8k-file cache costs ~0.2 GB of
reads. mtime is not used. `download_minute_extra` also records each rewritten day under
`minute_extra` in the manifest. `None` (no baseline caching) when there is no manifest.
Excluded: `experiment_runner/` (package), `experiment_promoter.py`, `cli.py`, `engine_digest.py`.
The module walk is static (every `import` / `from … import` in a module, including
function-level ones and literal `importlib.import_module(...)`, resolved against the repo
and followed transitively) because the engine imports lazily — a `sys.modules` walk after
importing the entry points would miss e.g. `universe → app.research.alt_orb`. New engine
modules (`backtest/live_entry.py`, `backtest/macro_calendar.py`) are included as soon as
anything in the closure imports them. Editing docs/, app/routers/ or the runner does not
change the digest; editing any engine module, uv.lock, the environment or the data does.
alt-agi requires primary and replication to report the same `engine_digest` and
`baseline_digest`.

### Replications run the primary's engine

The engine closure (especially with the live entry path) changes most nights, and a
replication runs on a later night than its primary. So **primaries** run on the current
clean origin/main, and **replications** run the code at the primary's `engine_ref`,
which alt-agi echoes in the claim (`pinned.engine_ref`, with `pinned.engine_digest` /
`pinned.baseline_digest`; fallback `experiment.evaluation_plan.primary_engine_ref`):

1. the sha must be 40-hex and an ancestor of origin/main (`git merge-base
   --is-ancestor`), otherwise runner-failure (`PinError`);
2. `~/.altoguarda/experiment-runner/pinned/<sha>` is created (`git worktree add
   --detach <sha>`) or reused (reset + clean if not clean at the sha);
3. both arms run in a subprocess **from that tree**: `python -m backtest.cli
   experiment-arm --request <runs>/<id>/replication/arm-request.json --out
   .../arm-result.json` (PYTHONPATH/cwd = pinned tree; it refuses unless it imported the
   pinned tree's code at the sha). The pinned code validates overrides against its own
   catalog, runs the engine, computes the arm metrics and its `engine_digest`;
4. the parent (latest main) only handles alt-agi, persistence and posting. If the
   pinned tree's `engine_digest` differs from the primary's (environment or data drift)
   the result says so in `notes` and alt-agi decides; `engine_ref` = the pinned sha.

Pinned worktrees unused for 30 days are removed (`git worktree remove`). Only commits
that contain the `experiment-arm` command can be pinned.
`BACKTEST_DATA_DIR` stays on the shared read-only cache (default
`$ALT_BACKEND_REPO_DIR/backtest_data`). `--print-catalog` / `--dry-run` work from any
checkout (local output only, never posted).

## Commands

```sh
python -m backtest.cli experiments --print-catalog          # what agents may change
python -m backtest.cli experiments --once                   # one claimed experiment
python -m backtest.cli experiments --once --max-hours 6     # extra wall-clock cap
python -m backtest.cli experiments --dry-run --start 2022-06-01 --end 2022-06-08 \
    --override rvol_min=1.5 --override breakeven_at_r=1.0     # local, no alt-agi
python -m backtest.cli experiments-promote                  # PRs + PR-state sync
```

Exit codes (`experiments`): 0 ran and posted / nothing queued, 1 the claimed experiment
failed (runner-failure posted; alt-agi requeues by attempts), 2 refused (quiet hours or
missing token, or the engine checkout is not clean at origin/main).
`experiments-promote`: 0 ok, 1 at least one item failed safely.

## Safety rails

- **Never during the live session**: the nightly script refuses every step (runner,
  promoter, issue filer) 07:30–16:15 ET on weekdays; the runner refuses 07:30–16:15 ET
  on NYSE trading days and re-checks before every simulated day.
- **Hard deadline**: `--deadline-et` (default 07:00 ET; a value inside 07:30–16:15 is
  rejected) capped at the next trading-day 07:30 ET (a 07:15 wake-up start no longer
  runs until tomorrow 07:00) and at `--max-hours`. Refuses to start with < 30 minutes
  left. A running arm is aborted at the next simulated day and a runner-failure is
  posted. Each simulated day also projects the finish of every remaining arm-day
  (rate so far x 1.1); a claim that cannot finish is aborted as soon as that is known.
- **Ambiguity modes (contract v1.5)**: on an engine with `StrategyParams.ambiguity_mode`
  every arm runs under `conservative` and `optimistic` (about twice the runtime; the
  baseline cache is keyed per mode) and the result carries `modes`, top-level `arms` =
  conservative. Older engines (e.g. a replication pinned before #54) post `arms` only
  and alt-agi marks the verdict provisional. The catalog `fidelity` block is derived
  from the engine (`experiment_catalog.engine_features()`).
- **Fidelity bracket corners (contract v1.6)**: on an engine with `fill_mode`,
  `exit_order` and `agi_sizing` every arm runs at the corners of
  `experiment_catalog.corner_set` and `modes` is keyed by corner name:
  `amb=conservative|fill=through|exit=stop_first|agi=max_haircut` (all-pessimistic; top-level
  `arms` mirror it), `amb=optimistic|fill=touch|exit=target_first|agi=off`
  (all-optimistic), plus `amb=conservative|fill=through|exit=target_first|agi=max_haircut`
  when an override touches `profit_target_r`, `breakeven_at_r` or
  `eod_exit_min_before_close`. The baseline cache is keyed per corner (shared across
  experiments). The production preset models the live daily-loss limit
  (`ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD` default) exactly: entry block + flatten.
- **Account scale (pinned live equity)**: every arm is sized at the live paper account
  equity with compounding off. A primary reads it from the api pod's read-only
  `GET /api/v1/live/account` (Alpaca `/v2/account` proxied by the pod; the runner never
  calls Alpaca) and pins it in `$EXPERIMENT_STATE_DIR/equity-pins/<experiment_id>.json`
  before any engine run; replications and forward runs reuse the pin (a forward run
  of an experiment without one pins the live equity at its first forward claim, reused by
  every later forward window). The equity
  and the compounding flag are part of `baseline_digest`, so a replication sized
  differently is "baseline changed" at alt-agi. Missing key, unreachable pod, non-200,
  status other than `ACTIVE` or non-positive equity → runner-failure
  `equity_unavailable: ...`; a replication without a pin → `equity_pin_missing: ...`. There
  is no $100k fallback. The pinned equity is in the result notes. Limitation: freshness
  cannot be checked — the pod stamps `as_of` with its own fetch time while proxying Alpaca
  live, so the runner only knows the pod answered now with an ACTIVE account.
  Expected after deploying this: primaries that ran before equity pinning have no pin, so
  their replications fail with `equity_pin_missing` (fail closed) until alt-agi requeues
  a fresh primary; they were sized at the simulated $100k and could not replicate anyway.
- **Research-only params**: catalog params without a live promotion target
  (`PROMOTION_MAP` unmapped: `profit_target_r` — live has no take-profit leg — and
  `rvol_min`) carry a `research_only` fidelity gap, so `fidelity_ok=false` and every
  verdict on them stays provisional.
- **Machine-readable failures**: runner-failure `error` starts with a reason token —
  `window_too_long estimated_hours=H available_hours=A runs=R days=D: ...` when even a full
  night (20:05 → deadline) cannot fit the claim, `equity_unavailable`,
  `equity_pin_missing`. A claim that merely does not fit *tonight* stays a plain
  `DeadlineExceeded` (retried).
- **Required corners**: the catalog publishes `required_corners` = the two extreme corners
  every result carries (alt-agi refuses a result missing one). The exit_order corner posted
  for exit-param overrides is not declared required (needs a per-parameter field in
  alt-agi's catalog contract).
- **Runtime budget**: measured 6.2 s per arm-day (one engine run over one trading day,
  production preset, nice 19, 2022 sample). A 3-year window (~756 trading days):
  2 corners = 2.6 h with cached baselines / 5.2 h cold; 3 corners (exit params) = 3.9 h /
  7.8 h — all inside 20:05 → 07:00 (10.9 h, x1.1 safety). The measured rate is persisted
  in `<runs>/arm-day-rate.json` (override: `EXPERIMENT_SECONDS_PER_ARM_DAY`); a claim
  whose estimate (`runs x days x rate x 1.1`) passes the deadline is refused before any
  engine run, and the per-day projection still aborts a running claim that falls behind.
- **Outage-safe results**: a result is persisted as
  `<runs>/<id>/<phase>/runner-result.pending.json` before posting; if alt-agi is
  unreachable, times out or answers 5xx / 408 / 429 it stays pending and is re-posted
  (unexpired claims only) before anything new is claimed; no new claim is made while one
  is still pending. Only a definitive 4xx (not 408/429) renames it
  `runner-result.rejected.json` and posts runner-failure.
- **Path-safe claims**: experiment ids must match `[A-Za-z0-9][A-Za-z0-9._-]{0,99}`
  and phase must be `primary`/`replication` before anything touches the filesystem;
  a bad claim is reported via runner-failure (id URL-quoted).
- **Low priority**: `os.nice(19)` plus launchd `Nice`/`LowPriorityIO`; the live worker
  shares the machine.
- **Read-only data**: only reads `BACKTEST_DATA_DIR`; writes only `BACKTEST_RUNS_DIR`.
- **Defense in depth**: overrides are re-validated against the local catalog (names,
  types, bounds/choices, 1–3 overrides, none equal to current) and the claim's
  `catalog_version` must equal the local one, otherwise runner-failure.
- **Tokens**: only in the `Authorization` header; never logged or put in error text.
- **No verdicts here**: alt-agi computes deltas, the paired per-day t-test and the verdict.
- **Clean engine only**: see "Pinned engine checkout".

## What the runner does

1. `PUT /v1/experiments/catalog` (idempotent by content).
2. `POST /v1/experiments/claim` → 204: exit 0.
3. Baseline = `production()` over the claimed window (primary or replication); variant =
   `dataclasses.replace(production().params, **overrides)`. Both use the same data and
   candidate builder.
4. Baseline results are cached under `BACKTEST_RUNS_DIR/baselines/<key>/` keyed by
   (engine_digest, baseline_digest, window) — not engine_ref, so an unrelated commit on
   main keeps the cache. Not cached when there is no data manifest.
5. Metrics per arm for full / in-sample / out-of-sample from the claim's split dates:
   n_trades, mean_r, std_r, hit_ratio, expectancy_r, profit_factor (capped at 1000 when
   there are no losses), sharpe (daily, rf=0), max_drawdown (negative fraction), total_return.
   Segment equity metrics start from that segment's first-day equity. Each segment also
   carries `daily`: `[{date, sum_r, n}]` for every NYSE trading day of the segment
   (zero-trade days included), identical across arms — alt-agi's paired test input.
   The body carries `baseline_digest` (sha256 of the baseline's effective params,
   window-independent, so primary and replication must match).
6. `POST /v1/experiments/{id}/runner-result` (label `BAR_MODELED`), with notes such as
   how many candidates had no cached minute bars.

Runtime: ~7 s per trading day per arm nice'd on this Mac (smoke: 6 days × 2 arms in
89 s), so a 3-year window is roughly 1.5 h per arm; a cached baseline halves that.

## Promotion

`experiments-promote` reads `GET /v1/experiments/promotions`:

- **PROMOTABLE** → looks for an existing PR on head branch `experiment/<id>` whose body
  carries the exact marker `<!-- alt-agi-experiment-id: <id> -->` (both required; no
  body search — body text is partly agent-written and search is fuzzy); if found,
  records it. A remote `experiment/<id>` branch left by an earlier run is reused only
  if its tree is identical, otherwise the item fails as a conflict (never
  force-pushed over; new branches are pushed with a "must not exist" lease). Otherwise: temporary worktree on
  `origin/main` with branch `experiment/<id>`, applies the minimal textual edit from
  `PROMOTION_MAP` (each location must match exactly once and hold the catalog's current
  value, edited Python must compile), pushes, `gh pr create`, removes the worktree, and
  `POST /v1/experiments/{id}/promotion-pr`.
- **PR_OPENED** → `gh pr view` state; MERGED/CLOSED → `POST .../promotion-status`.

The agent's hypothesis is fenced in a code block in the PR body with @-mentions,
#/GH- references, HTML comments and the marker word neutralised (zero-width space), so
it cannot ping anyone, close the fence or forge the marker.

Catalog: `rvol_min`, `top_n`, `min_open_price`, `dead_zone` (time_range: min 09:35,
max 15:55, max_minutes 120), `entry_cutoff_min_before_close`,
`eod_exit_min_before_close`, `profit_target_r`, `breakeven_at_r`. `stop_mode` (defines
the R unit) and sizing params (`risk_per_trade`, `max_symbol_notional_pct`,
`liquidity_cap_pct`, `min_quantity`) are excluded — not evaluated in R units (listed in
`not_backtestable`).

Not automatically promotable (fail safe with the reason): `rvol_min` (its live constant
`RULE_MANIFEST["rvol_threshold"]` also drives the unmodelled premarket TradingView RVOL
filter and `orb_full_universe`), and parameters without a live code path (`dead_zone` —
removed from live 2026-12-01, `profit_target_r`): nothing is
pushed and the item is retried each night until a human handles it or alt-agi rejects it.

## Forward confirmation and reversals (contract v1.7)

Nightly order (`ops/experiment-nightly.sh`): drift monitor (`drift`, see below) → re-post pending results
(`experiments --repost-only`) → forward claims (`experiments --phases forward`) →
experiment claims (`experiments --once`, phases primary/replication/forward) →
promotions (`experiments-promote`) → reversals (`experiments-revert`) → issue filer.

- **Phases**: the claim body is `{"phases": [...]}`. "forward" is listed only when
  `ALPACA_KEY_ID` / `ALPACA_SECRET_KEY` (market data) are set; an alt-agi that answers 422
  to "forward" is re-asked without it. The fallback only helps against v1.7 servers: a
  pre-v1.7 alt-agi ignores the body and may hand a forward-only invocation
  (`--phases forward`) a primary claim, which the runner rejects (ClaimError) — keep
  alt-agi at v1.7+ (3cf066f or later) before enabling forward keys.
- **Forward asset list**: copied from the research cache's `assets.parquet` and re-copied
  whenever that file's content changes (sha256 stamp); symbols listed after the research
  cache was built are absent from forward runs (paired: both arms equally).
- **Leftover revert branch**: a closed-unmerged revert PR leaves `experiment-revert/<id>`;
  the next revert refuses with a message naming the `git push origin --delete` command.
- **Forward data**: bars for the forward window go to `FORWARD_DATA_DIR` (default
  `~/.altoguarda/forward_data/`), never `backtest_data/` (a root equal to, inside or
  containing the research cache is refused). `backtest/forward_data.py` runs the existing
  downloader in a child process bound to that root: daily + raw daily over 400 calendar days
  (SMA200 / ATR history; re-fetched and merged each time), prefilter + opening-5 from 15
  sessions before the window (RVOL baseline), minute bars for the window. Per-day datasets
  are append-only; the manifest + file fingerprints form the data digest. The asset list is
  a read-only copy of the research cache's `assets.parquet` (Alpaca's assets endpoint is on
  the trading host and is never called), so symbols listed later are absent.
- **Forward run**: baseline = the old values, variant = the promoted values, both on the
  CURRENT preset (each arm overrides only what differs from it), at every corner, with the
  current engine (clean origin/main) in an `experiment-arm` child bound to the forward cache.
  The result is posted with `phase: "forward"` and kept under
  `<runs>/<id>/forward-<window end>/`. Download problems → runner-failure
  `forward_data_unavailable: ...`.
- **Reversals**: `experiments-revert` (promoter token) reads `GET /v1/experiments/reversals`.
  For REVERSAL_PROPOSED it opens a REVERT PR on `experiment-revert/<id>` with marker
  `<!-- alt-agi-experiment-revert: <id> -->`: the exact inverse edit at the PROMOTION_MAP
  locations. Production must still hold the promoted values, the edit must compile, and
  putting the promoted values back must reproduce the original files. Then it posts
  `/reversal-pr`. REVERSAL_PR_OPENED is synced through `/reversal-status`: merged →
  REVERTED, closed → MONITORING. Lookup uses the head branch + exact marker only; an OPEN or
  MERGED PR is reused, and PRs closed unmerged belong to earlier cycles. A remote branch
  with different content is never force-pushed: delete it by hand. Nothing is ever merged.

## Backtest-vs-live drift monitor

How faithfully does the engine reproduce the live paper session? Every night, before the
experiment steps, `ops/experiment-nightly.sh` runs

```sh
python -m backtest.cli drift --max-minutes 20             # latest completed session
python -m backtest.cli drift --date 2026-12-17 [--out PATH] [--equity N] [--scope S]
```

(`backtest/drift.py`). It reads live session D from PostgreSQL inside a READ ONLY
transaction, replays D through the engine's live-entry path (`production()` params,
`ambiguity_mode` conservative AND optimistic) and writes
`$BACKTEST_RUNS_DIR/drift/<D>.json` (nightly: `<runner worktree>/backtest_runs/experiments/drift/`;
`~/.altoguarda/experiment-runner/drift/` when `BACKTEST_RUNS_DIR` is unset), atomically.
It is deterministic computation on the host only: no LLM, nothing in the api or worker
pods, no order path imported (pinned by `tests/backtest/test_drift.py`). Exit codes: 0
report written or a documented skip, 1 failure (incl. the 20 min bound), 2 refused
(07:30–16:15 ET on a NYSE trading day). The nightly folds it into the worst exit code and
always continues with the next step.

**Universe isolated by design.** The replay universe is the frozen 09:35 list live traded,
`orb_opening_ranges` for the session (OR OHLC, OR volume, `liquidity_volume` for the
liquidity cap, RVOL, rank, is_bullish, ATR14), plus `orb_universe.prior_close` (RS check;
SPY's is the benchmark) and `source = 'etf_floor'` (SPY/QQQ market orders). Regime flags
come from `orb_sessions.session_stats` (`spy_below_sma200`, `vix_stress`). So the report
measures entry and exit logic only; universe selection is a separately tracked gap.
`input_mismatches` lists candidates whose stored entry_limit / stop differ from what the
engine derives.

**Metrics** (per mode under `modes`; top-level `metrics` = conservative):

| Metric | Definition |
|---|---|
| entered | live: an `orb_positions` row exists (filled or not); sim: the engine placed an order (filled, or cancelled by TTL / loss flatten) |
| `decision_parity` | symbols whose entered flag matches / U, where U = live-entered ∪ sim-entered ∪ symbols live rejected with a trigger (`orb_signals` without a position). `null` when U is empty |
| `entry_match_rate` | filled on both sides / filled on either side (`null` if none) |
| `exit_reason_match_rate` | over both-filled symbols, live `classify_exit` reason == sim reason (STOP/BREAKEVEN → stopped, EOD/EOD_DATA_GAP/DAILY_LOSS_FLATTEN → eod) |
| per symbol | entry both / live_only / sim_only / neither, `entry_time_delta_min` (sim fill bar start − live `filled_at`), `entry_price_delta_bps`, exit reasons, P&L delta |
| `pnl_live`, `pnl_sim_conservative`, `pnl_sim_optimistic` | live `realized_pnl_usd` (gross) vs sim gross P&L (sim net, with the cost model, is `modes.<m>.pnl_sim_net`) |
| `pnl_gap` | `pnl_sim_conservative − pnl_live` (positive = the backtest is more optimistic) |

**Target:** `decision_parity ≥ 0.95` is healthy (`metrics.healthy`). A parity drop means
the entry state machine no longer matches live: investigate before trusting any
backtest-driven decision. P&L gaps are expected to be non-zero (bar model, queue
position). `engine_digest` (over the day's bar file digest, `inputs.data_digest`) and
`inputs.live_digest` (sha256 of the live extraction, stored in the report under `live`)
make a report reproducible. `backtest/drift.py` is not in the engine digest closure.

**Inputs and wiring.**

- `ALTOGUARDA_DRIFT_DATABASE_URL` (required; without it the step logs and skips with
  exit 0): a read-only DSN, e.g.
  `postgresql://alt_paper_reader:<vault_reader_db_password>@127.0.0.1:<port>/observer`.
  `alt_paper_reader` already has `SELECT` on every table (`ops/portable/setup_db.py`); the
  tool also forces `default_transaction_read_only` and a READ ONLY transaction. The db pod
  publishes no host port today (`kube/db.yaml`), so the deploy must add a loopback-only
  `hostPort` (`hostIP: 127.0.0.1`) for 5432 and write the DSN into `experiment-runner.env`
  via `host_client_env_files` in `ansible/deploy.yml` (`ALTOGUARDA_DRIFT_DATABASE_URL:
  "postgresql://alt_paper_reader:{{ vault_reader_db_password }}@127.0.0.1:<port>/observer"`).
  Optional `ALTOGUARDA_DRIFT_SCOPE` picks an `orb_sessions.scope` (default: newest row).
- Bars: 1-minute SIP bars of D (`adjustment=raw`, 09:30–16:00 ET) for the candidates +
  SPY, via the market-data-only client (`ALPACA_KEY_ID` / `ALPACA_SECRET_KEY`, already in
  `experiment-runner.env`) into `DRIFT_DATA_DIR` (default `~/.altoguarda/drift_data/`),
  append-only per day. That root may not overlap `BACKTEST_DATA_DIR` or `FORWARD_DATA_DIR`
  (adding files under the forward root would change the forward arms' data digest). No
  keys and bars missing → `status: "no_market_data"` report (live side only), exit 0.
- Equity: the live account equity now (`ALTOGUARDA_API_URL` + `ALTOGUARDA_API_READER_KEY`,
  as for the runner) minus the realized P&L of every position of a session on/after D, i.e.
  the session's start equity when nothing else moved the account. `--equity` overrides;
  with neither, 100 000 and `equity.source = "default"` (decisions still compare,
  quantities and P&L do not).

**Known gaps** (why parity is not 1.0 by construction):

- universe: isolated by design (frozen live list); selection drift is not measured here;
- bars: live triggers on the IEX stream, the replay uses SIP 1-minute bars; a crossing or
  confirmation that happened on IEX prints may not appear the same in SIP bars, and the
  intra-bar order is bracketed by the two ambiguity modes;
- queue position / partial fills: a touch of the limit fills in the sim (`fill_mode
  touch`); live may not fill (an entry unfilled live can fill in the sim);
- live `filled_at` is stamped at submission, so entry time deltas are within one bar;
- sizing: the replay runs `agi_sizing off` (live runs alt-agi `active_paper`
  multipliers) with code-default risk settings; live env overrides are not read.

## Calibration export (L1, Fridays)

On Fridays (ET) the nightly job also measures live entry slippage. It runs
`backtest.cli calibration-export` over the read-only DSN, `ALTOGUARDA_DRIFT_DATABASE_URL`.
`ops/calibration-pr.sh` then proposes the record (`C-<date>-entry-slippage.yaml`) to
rrbanda/alt-data as a PR:

- it validates the record with alt-data's own `scripts/validate.py`;
- it runs from a temporary worktree, so the operator's checkout (`$ALT_DATA_REPO_DIR`,
  default `~/workspace/alt-data`) is never touched;
- it is idempotent, and it never merges.

Records are **provisional**, segmented by worker config digest. Adopting a segment into the
backtest cost model is a separate reviewed change, and only for segments marked `adoptable`
(n >= 100 fills).
