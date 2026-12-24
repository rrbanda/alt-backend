#!/bin/sh
# Strategy Lab host job (alt-agi spec 0017, ADR-010 §4). Run from the pinned runner worktree by the
# lab bootstrap (rrbanda/alt-infra host/alt-backend/lab-runner/, installed by the deploy; launchd runs
# that installed copy). Every run:
#   1. handoff: an agent-strategy issue for each newly approved spec; the head sha of each engineer PR
#      whose Strategy PR gate passed is registered with alt-agi (lab_handoff.py)
#   2. once: claim at most one trial step and run it in the sandbox container (no network, read-only,
#      no secrets) at the pinned commit of the strategy PR; post the result to alt-agi
#   3. once a day (first run after 20:00 ET): publish the knowledge catalog from alt-data
# Never during live hours (07:30-16:15 ET on a weekday): the sandbox must not compete with the worker.
# Secrets come from ENV_FILE (chmod 600; the experiment runner's alt-agi token), never from here.
set -u
STATE_DIR="${LAB_STATE_DIR:-$HOME/.altoguarda/lab-runner}"
RUNNER_DIR="${LAB_RUNNER_DIR:-$STATE_DIR/alt-backend}"
VENV="${LAB_VENV_DIR:-$STATE_DIR/venv}"
ENV_FILE="${LAB_ENV_FILE:-$HOME/.config/alt-backend/experiment-runner.env}"
UV="${UV_BIN:-uv}"

if [ -f "$ENV_FILE" ]; then
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
fi

die() { echo "lab-runner: $*" >&2; exit 2; }

now_et="$(TZ=America/New_York date +%u%H%M)" || die "cannot read the ET clock"
dow="${now_et%????}"
hm="${now_et#?}"
if [ "$dow" -le 5 ] && [ "$hm" -ge 730 ] && [ "$hm" -lt 1615 ]; then
  echo "lab-runner: live hours (07:30-16:15 ET on a weekday): nothing to do"
  exit 0
fi

[ -f "$RUNNER_DIR/pyproject.toml" ] || die "no runner worktree at $RUNNER_DIR (the bootstrap creates it)"
commit="$(git -C "$RUNNER_DIR" rev-parse HEAD)" || die "rev-parse failed"
stamp="$VENV/.alt-backend-commit"
if [ ! -x "$VENV/bin/python" ] || [ "$(cat "$stamp" 2>/dev/null)" != "$commit" ]; then
  [ -x "$VENV/bin/python" ] || "$UV" venv --quiet "$VENV" || die "uv venv failed"
  (cd "$RUNNER_DIR" && "$UV" pip install --quiet --python "$VENV/bin/python" -e ".[backtest]") \
    || die "dependency install failed"
  echo "$commit" > "$stamp"
fi
PY="$VENV/bin/python"
export LAB_RUNNER_STATE="${LAB_RUNNER_STATE:-$STATE_DIR/trials}"

worst=0
step() {
  name="$1"; shift
  if (cd "$RUNNER_DIR" && "$PY" -m backtest.strategy_sim.lab_runner "$@"); then
    echo "lab-runner: $name ok"
  else
    rc=$?; echo "lab-runner: $name failed (exit $rc)" >&2; [ "$rc" -gt "$worst" ] && worst=$rc
  fi
}
step handoff handoff
step trial once

today="$(TZ=America/New_York date +%F)"
if [ "$hm" -ge 2000 ] && [ "$(cat "$STATE_DIR/knowledge-published" 2>/dev/null)" != "$today" ]; then
  if (cd "$RUNNER_DIR" && "$PY" -m backtest.strategy_sim.lab_knowledge publish); then
    echo "$today" > "$STATE_DIR/knowledge-published"
  else
    echo "lab-runner: knowledge publish failed" >&2; worst=1
  fi
fi
exit "$worst"
