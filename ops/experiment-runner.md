# Experiment runner (alt-agi experiment loop, runner + promoter side)

Agent-proposed strategy experiments are queued in alt-agi, run here as deterministic
backtests, evaluated by alt-agi against pre-registered thresholds (primary window, then a
non-overlapping replication window), and a passing experiment ends as an **open PR** on
this repo. Nothing is merged or applied to the worker automatically. Contract:
alt-agi `experiment-loop-contract` v1 + v1.1.

| Piece | File |
|---|---|
| Parameter catalog (allowlist, bounds, `not_backtestable`, promotion map) | `backtest/experiment_catalog.py` |
| Runner (catalog publish, claim, baseline/variant, metrics, result/failure) | `backtest/experiment_runner.py` |
| Promoter (PRs for PROMOTABLE experiments, PR-state sync) | `backtest/experiment_promoter.py` |
| Nightly wrapper | `ops/experiment-nightly.sh` |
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
BACKTEST_RUNS_DIR=/Users/<you>/workspace/alt-backend/backtest_runs/experiments
# optional third step: alt-agi's issue filer
# ALT_AGI_FILE_AGENT_ISSUES=/Users/<you>/alt-agi/scripts/file_agent_issues.py
```

`gh` must be authenticated (`gh auth status`) with push + PR rights on
`rrbanda/alt-backend` for the promoter.

Install the nightly job (optional, opt-in):

```sh
sed "s#/Users/CHANGE_ME#$HOME#g" ops/launchd/com.altoguarda.experiment-runner.plist \
  > ~/Library/LaunchAgents/com.altoguarda.experiment-runner.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.altoguarda.experiment-runner.plist
```

launchd fires at 20:05 **local** time; this Mac runs on US/Eastern. Uninstall with
`launchctl bootout gui/$(id -u)/com.altoguarda.experiment-runner`.

## Commands

```sh
python -m backtest.cli experiments --print-catalog          # what agents may change
python -m backtest.cli experiments --once                   # one claimed experiment
python -m backtest.cli experiments --once --max-hours 6     # extra wall-clock cap
python -m backtest.cli experiments --dry-run --start 2022-06-01 --end 2022-06-08 \
    --override rvol_min=1.5 --override dead_zone=null       # local, no alt-agi
python -m backtest.cli experiments-promote                  # PRs + PR-state sync
```

Exit codes (`experiments`): 0 ran and posted / nothing queued, 1 the claimed experiment
failed (runner-failure posted; alt-agi requeues by attempts), 2 refused (quiet hours or
missing token). `experiments-promote`: 0 ok, 1 at least one item failed safely.

## Safety rails

- **Never during the live session**: refuses 07:30–16:15 ET on NYSE trading days.
- **Hard deadline**: `--deadline-et` (default 07:00 ET). A running arm is aborted at the
  next simulated day and a runner-failure is posted.
- **Low priority**: `os.nice(19)` plus launchd `Nice`/`LowPriorityIO`; the live worker
  shares the machine.
- **Read-only data**: only reads `BACKTEST_DATA_DIR`; writes only `BACKTEST_RUNS_DIR`.
- **Defense in depth**: overrides are re-validated against the local catalog (names,
  types, bounds/choices, 1–3 overrides, none equal to current) and the claim's
  `catalog_version` must equal the local one, otherwise runner-failure.
- **Tokens**: only in the `Authorization` header; never logged or put in error text.
- **No verdicts here**: alt-agi computes deltas, Welch p and the verdict.

## What the runner does

1. `PUT /v1/experiments/catalog` (idempotent by content).
2. `POST /v1/experiments/claim` → 204: exit 0.
3. Baseline = `production()` over the claimed window (primary or replication); variant =
   `dataclasses.replace(production().params, **overrides)`. Both use the same data and
   candidate builder.
4. Baseline results are cached under `BACKTEST_RUNS_DIR/baselines/<key>/` keyed by
   (config_hash, window, engine_ref = git sha, sha256 of `backtest_data/manifest.json`).
   Not cached when the engine tree (`backtest/`, `app/`) is dirty or there is no manifest.
5. Metrics per arm for full / in-sample / out-of-sample from the claim's split dates:
   n_trades, mean_r, std_r, hit_ratio, expectancy_r, profit_factor (capped at 1000 when
   there are no losses), sharpe (daily, rf=0), max_drawdown (negative fraction), total_return.
   Segment equity metrics start from that segment's first-day equity.
6. `POST /v1/experiments/{id}/runner-result` (label `BAR_MODELED`), with notes such as
   how many candidates had no cached minute bars.

Runtime: ~7 s per trading day per arm nice'd on this Mac (smoke: 6 days × 2 arms in
89 s), so a 3-year window is roughly 1.5 h per arm; a cached baseline halves that.

## Promotion

`experiments-promote` reads `GET /v1/experiments/promotions`:

- **PROMOTABLE** → looks for an existing PR (head `experiment/<id>`, or body marker
  `alt-agi-experiment-id: <id>`); if found, records it. Otherwise: temporary worktree on
  `origin/main` with branch `experiment/<id>`, applies the minimal textual edit from
  `PROMOTION_MAP` (each location must match exactly once and hold the catalog's current
  value, edited Python must compile), pushes, `gh pr create`, removes the worktree, and
  `POST /v1/experiments/{id}/promotion-pr`.
- **PR_OPENED** → `gh pr view` state; MERGED/CLOSED → `POST .../promotion-status`.

Parameters without a production constant (`dead_zone` — live does not enforce one,
`stop_mode`, `profit_target_r`, `breakeven_at_r`) fail safe with the reason: nothing is
pushed and the item is retried each night until a human handles it or alt-agi rejects it.
