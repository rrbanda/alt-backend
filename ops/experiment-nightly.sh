#!/bin/sh
# Nightly experiment loop. Run from the pinned runner worktree by the experiment bootstrap
# (rrbanda/alt-infra host/experiment-runner/, installed to ~/.altoguarda/experiment-runner/bin/
# by the deploy; launchd runs that installed copy, never a script in a working copy).
#   0. refresh a DEDICATED runner worktree pinned to origin/main (never a working copy)
#      and refuse to continue unless it is clean and HEAD == origin/main
#   d. drift monitor: replay the latest completed live session through the engine and
#      write $BACKTEST_RUNS_DIR/drift/<date>.json (read-only DB, market data only; bounded
#      to 20 min; skips cleanly without ALTOGUARDA_DRIFT_DATABASE_URL or Alpaca keys)
#   e. calibration (Fridays ET): export live entry slippage, propose it to rrbanda/alt-data as a
#      PR via ops/calibration-pr.sh (validated; never merges; backtest/calibration.py)
#   g. lever guard: an active alt-agi lever alt-agi measured as HURTS gets a switch-off PR
#      (ALT_AGI_LEVERS_DISABLED; never merges; backtest/lever_guard.py)
#   1. re-post results persisted while alt-agi was unreachable
#   2. forward claims (contract v1.7): re-test merged promotions on the sessions traded
#      since the merge (bars into FORWARD_DATA_DIR, never backtest_data/); short windows
#   3. run at most one queued alt-agi experiment (backtest, nice'd, aborts at 07:00 ET)
#   4. open / sync promotion PRs for PROMOTABLE experiments (never merges)
#   5. open / sync REVERT PRs for REVERSAL_PROPOSED experiments (never merges)
#   6. optionally run alt-agi's scripts/file_agent_issues.py
# Steps d, g and 1-6 each run even if the previous one failed; the exit code is the worst
# step's.
# The live-hours gate or step 0 failing aborts everything (exit 2).
# Secrets come from ENV_FILE (chmod 600), never from this script or the plist.
set -u
# Main clone: used only as the object store for `git worktree add`; its working tree is
# never read, built or modified.
MAIN_REPO="${ALT_BACKEND_REPO_DIR:-$HOME/workspace/alt-backend}"
STATE_DIR="${EXPERIMENT_STATE_DIR:-$HOME/.altoguarda/experiment-runner}"
RUNNER_DIR="${EXPERIMENT_RUNNER_DIR:-$STATE_DIR/alt-backend}"
VENV="${EXPERIMENT_VENV_DIR:-$STATE_DIR/venv}"
ENV_FILE="${EXPERIMENT_ENV_FILE:-$HOME/.config/alt-backend/experiment-runner.env}"
UV="${UV_BIN:-uv}"

if [ -f "$ENV_FILE" ]; then
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
fi

die() { echo "experiment-nightly: $*" >&2; exit 2; }

# Live-hours gate for EVERY step (runner, promoter, issue filer): never 07:30-16:15 ET
# on a weekday. Holiday-agnostic on purpose (conservative); the runner itself also
# checks the NYSE calendar and caps its deadline at the next trading-day 07:30.
now_et="$(TZ=America/New_York date +%u%H%M)" || die "cannot read the ET clock"
dow="${now_et%????}"
hm="${now_et#?}"
if [ "$dow" -le 5 ] && [ "$hm" -ge 730 ] && [ "$hm" -lt 1615 ]; then
  die "refusing to run during live hours (07:30-16:15 ET on a weekday)"
fi

# --- 0. pinned, clean checkout -------------------------------------------------------
mkdir -p "$STATE_DIR" || die "cannot create $STATE_DIR"
if [ ! -e "$RUNNER_DIR/.git" ]; then
  git -C "$MAIN_REPO" fetch --quiet origin || die "fetch failed in $MAIN_REPO"
  git -C "$MAIN_REPO" worktree prune
  git -C "$MAIN_REPO" worktree add --detach "$RUNNER_DIR" origin/main \
    || die "cannot create runner worktree $RUNNER_DIR"
else
  git -C "$RUNNER_DIR" fetch --quiet origin || die "fetch failed in $RUNNER_DIR"
  git -C "$RUNNER_DIR" checkout --quiet --detach origin/main \
    || die "cannot check out origin/main in $RUNNER_DIR"
  # backtest_runs holds the baseline cache (git-ignored); .venv is never used (see VENV)
  git -C "$RUNNER_DIR" clean -fdxq -e backtest_runs -e .venv || die "git clean failed"
fi
dirty="$(git -C "$RUNNER_DIR" status --porcelain)" || die "git status failed"
[ -z "$dirty" ] || die "runner worktree $RUNNER_DIR is not clean — refusing"
head="$(git -C "$RUNNER_DIR" rev-parse HEAD)" || die "rev-parse HEAD failed"
want="$(git -C "$RUNNER_DIR" rev-parse origin/main)" || die "rev-parse origin/main failed"
[ "$head" = "$want" ] || die "runner HEAD $head != origin/main $want — refusing"
echo "experiment-nightly: engine_ref $head ($RUNNER_DIR)"

# Environment lives outside the worktree and no lockfile is written, so `git status`
# stays empty (the runner re-checks it before claiming).
[ -x "$VENV/bin/python" ] || "$UV" venv --quiet "$VENV" || die "uv venv failed"
(cd "$RUNNER_DIR" && "$UV" pip install --quiet --python "$VENV/bin/python" -e ".[backtest]") \
  || die "dependency install failed"
PY="$VENV/bin/python"

# Read-only shared bar cache (outside the runner worktree); runs stay in the worktree.
: "${BACKTEST_DATA_DIR:=$MAIN_REPO/backtest_data}"
: "${BACKTEST_RUNS_DIR:=$RUNNER_DIR/backtest_runs/experiments}"
export BACKTEST_DATA_DIR BACKTEST_RUNS_DIR
[ -d "$BACKTEST_DATA_DIR" ] || die "BACKTEST_DATA_DIR $BACKTEST_DATA_DIR missing"

cd "$RUNNER_DIR" || die "cd $RUNNER_DIR failed"
# Forward bars live in their own cache (never under BACKTEST_DATA_DIR); downloading them
# needs ALPACA_KEY_ID / ALPACA_SECRET_KEY (market data only) in ENV_FILE — without them
# the runner simply does not claim forward windows.
: "${FORWARD_DATA_DIR:=$HOME/.altoguarda/forward_data}"
export FORWARD_DATA_DIR

rc=0
worst() { s=$1; [ "$s" -gt "$rc" ] && rc=$s; }
# d. backtest-vs-live drift (before the experiments; never blocks them: worst-of only).
# Bars go to DRIFT_DATA_DIR (never BACKTEST_DATA_DIR / FORWARD_DATA_DIR).
: "${DRIFT_DATA_DIR:=$HOME/.altoguarda/drift_data}"
export DRIFT_DATA_DIR
"$PY" -m backtest.cli drift --max-minutes 20 || worst $?
# e. L1 calibration (Fridays, ET): export entry slippage from live paper fills and propose it
#    to rrbanda/alt-data as a PR (validated; never merged here). Read-only DB, same DSN as drift.
if [ "$(TZ=America/New_York date +%u)" = "5" ]; then
  # the deploy's bootstrap provides its own bare mirror (rrbanda/alt-infra); any git repo works
  DATA_DIR="${ALT_DATA_REPO_DIR:-$HOME/workspace/alt-data}"
  if git -C "$DATA_DIR" rev-parse --git-dir >/dev/null 2>&1; then
    CAL_OUT="$(mktemp -d)"
    { "$PY" -m backtest.cli calibration-export --out "$CAL_OUT" \
        && sh "$RUNNER_DIR/ops/calibration-pr.sh" "$DATA_DIR" "$CAL_OUT" "$PY"; } || worst $?
    rm -rf "$CAL_OUT"
  else
    echo "experiment-nightly: calibration skipped — no alt-data checkout at $DATA_DIR" >&2
  fi
fi
# The switch-off PR targets the deploy repo (rrbanda/alt-infra), where kube/ lives.
INFRA_DIR="${ALT_INFRA_REPO_DIR:-$HOME/alt-infra}"
if [ -d "$INFRA_DIR/.git" ]; then
  "$PY" -m backtest.cli levers-guard --repo-dir "$INFRA_DIR" --github-repo rrbanda/alt-infra \
    || worst $?
else
  echo "experiment-nightly: lever guard skipped — no alt-infra checkout at $INFRA_DIR" >&2
  worst 1
fi
"$PY" -m backtest.cli experiments --repost-only || worst $?
"$PY" -m backtest.cli experiments --phases forward --once --max-hours 2 --deadline-et 07:00 || worst $?
"$PY" -m backtest.cli experiments --once --deadline-et 07:00 || worst $?
"$PY" -m backtest.cli experiments-promote --repo-dir "$RUNNER_DIR" || worst $?
"$PY" -m backtest.cli experiments-revert --repo-dir "$RUNNER_DIR" || worst $?
if [ -n "${ALT_AGI_FILE_AGENT_ISSUES:-}" ] && [ -f "$ALT_AGI_FILE_AGENT_ISSUES" ]; then
  "$UV" run --project "$(dirname "$(dirname "$ALT_AGI_FILE_AGENT_ISSUES")")" \
    python "$ALT_AGI_FILE_AGENT_ISSUES" || worst $?
fi
exit "$rc"
