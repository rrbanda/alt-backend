#!/bin/sh
# Nightly experiment loop (template — invoked by ops/launchd/com.altoguarda.experiment-runner.plist).
#   1. run at most one queued alt-agi experiment (backtest, nice'd, aborts at 07:00 ET)
#   2. open / sync promotion PRs for PROMOTABLE experiments (never merges)
#   3. optionally run alt-agi's scripts/file_agent_issues.py
# Each step runs even if the previous one failed; the exit code is the worst step's.
# Secrets come from ENV_FILE (chmod 600), never from this script or the plist.
set -u
REPO_DIR="${ALT_BACKEND_REPO_DIR:-$HOME/workspace/alt-backend}"
ENV_FILE="${EXPERIMENT_ENV_FILE:-$HOME/.config/alt-backend/experiment-runner.env}"
UV="${UV_BIN:-uv}"

if [ -f "$ENV_FILE" ]; then
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
fi
cd "$REPO_DIR" || exit 2
: "${BACKTEST_RUNS_DIR:=$REPO_DIR/backtest_runs/experiments}"
export BACKTEST_RUNS_DIR

rc=0
"$UV" run --extra backtest python -m backtest.cli experiments --once --deadline-et 07:00 || rc=$?
"$UV" run --extra backtest python -m backtest.cli experiments-promote || { s=$?; [ "$s" -gt "$rc" ] && rc=$s; }
if [ -n "${ALT_AGI_FILE_AGENT_ISSUES:-}" ] && [ -f "$ALT_AGI_FILE_AGENT_ISSUES" ]; then
  "$UV" run --project "$(dirname "$(dirname "$ALT_AGI_FILE_AGENT_ISSUES")")" \
    python "$ALT_AGI_FILE_AGENT_ISSUES" || { s=$?; [ "$s" -gt "$rc" ] && rc=$s; }
fi
exit "$rc"
