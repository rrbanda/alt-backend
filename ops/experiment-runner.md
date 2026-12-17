# Experiment runner (alt-agi experiment loop, runner + promoter side)

Agent-proposed strategy experiments are queued in alt-agi, run here as deterministic
backtests, evaluated by alt-agi against pre-registered thresholds (primary window, then a
non-overlapping replication window), and a passing experiment ends as an **open PR** on
this repo. Nothing is merged or applied to the worker automatically. Contract:
alt-agi `experiment-loop-contract` v1 + v1.1 + v1.2 + v1.3 + v1.4.

| Piece | File |
|---|---|
| Parameter catalog (allowlist, bounds, `not_backtestable`, promotion map) | `backtest/experiment_catalog.py` |
| Runner (catalog publish, claim, baseline/variant, metrics, result/failure) | `backtest/experiment_runner.py` |
| Promoter (PRs for PROMOTABLE experiments, PR-state sync) | `backtest/experiment_promoter.py` |
| Engine code digest (contract v1.4) | `backtest/engine_digest.py` |
| Nightly wrapper (runs from the pinned worktree) | `ops/experiment-nightly.sh` |
| launchd entry point (installed copy) | `ops/experiment-bootstrap.sh` |
| Installer (copies bootstrap, renders plist; never loads it) | `ops/install-experiment-runner.sh` |
| launchd template (not installed) | `ops/launchd/com.altoguarda.experiment-runner.plist` |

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
# defaults: BACKTEST_RUNS_DIR=<runner worktree>/backtest_runs/experiments,
# runner worktree ~/.altoguarda/experiment-runner/alt-backend, venv next to it
# optional third step: alt-agi's issue filer
# ALT_AGI_FILE_AGENT_ISSUES=/Users/<you>/alt-agi/scripts/file_agent_issues.py
```

`gh` must be authenticated (`gh auth status`) with push + PR rights on
`rrbanda/alt-backend` for the promoter.

Install the nightly job (optional, opt-in):

```sh
sh ops/install-experiment-runner.sh     # from a checkout of origin/main
cp ~/.altoguarda/experiment-runner/com.altoguarda.experiment-runner.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.altoguarda.experiment-runner.plist
```

launchd never runs a script from the main working copy. The installer copies
`ops/experiment-bootstrap.sh` to `~/.altoguarda/experiment-runner/bin/` and renders the
plist to point there. Each night the bootstrap only refreshes the pinned runner worktree
(`git fetch` + `git checkout --detach origin/main`, created from the main clone's object
store if missing) and then `exec`s `ops/experiment-nightly.sh` **from that pinned tree**,
so the nightly logic is always the merged origin/main version. Re-run the installer only
when the bootstrap or plist template changes.

launchd fires at 20:05 **local** time; this Mac runs on US/Eastern. Uninstall with
`launchctl bootout gui/$(id -u)/com.altoguarda.experiment-runner`.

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
`backtest.experiment_catalog`) — backtest/ modules and the app/ modules they import,
plus the parent package `__init__.py` files — followed by `uv.lock` (or `absent`), a
fingerprint of the interpreter's installed distributions (`name==version` + Python
major.minor; the lockfile is not tracked) and the data manifest digest (or `none`).
Excluded: `experiment_runner.py`, `experiment_promoter.py`, `cli.py`, `engine_digest.py`.
The module walk is static (every `import` / `from … import` in a module, including
function-level ones and literal `importlib.import_module(...)`, resolved against the repo
and followed transitively) because the engine imports lazily — a `sys.modules` walk after
importing the entry points would miss e.g. `universe → app.research.alt_orb`. New engine
modules (`backtest/live_entry.py`, `backtest/macro_calendar.py`) are included as soon as
anything in the closure imports them. Editing docs/, app/routers/ or the runner does not
change the digest; editing any engine module, uv.lock, the environment or the data does.
alt-agi requires primary and replication to report the same `engine_digest` and
`baseline_digest`.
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
  posted.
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
