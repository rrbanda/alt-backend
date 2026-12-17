#!/bin/sh
# Bootstrap for the nightly experiment loop. ops/install-experiment-runner.sh copies this
# file to ~/.altoguarda/experiment-runner/bin/ and launchd runs that copy — never a script
# from a working copy. It only refreshes the dedicated runner worktree to origin/main
# (fetch + checkout --detach; created from the main clone's object store if missing)
# and then execs ops/experiment-nightly.sh FROM that pinned tree, so the nightly logic
# that runs is always the reviewed origin/main version.
set -u
MAIN_REPO="${ALT_BACKEND_REPO_DIR:-$HOME/workspace/alt-backend}"
STATE_DIR="${EXPERIMENT_STATE_DIR:-$HOME/.altoguarda/experiment-runner}"
RUNNER_DIR="${EXPERIMENT_RUNNER_DIR:-$STATE_DIR/alt-backend}"
export ALT_BACKEND_REPO_DIR="$MAIN_REPO" EXPERIMENT_STATE_DIR="$STATE_DIR" \
  EXPERIMENT_RUNNER_DIR="$RUNNER_DIR"

die() { echo "experiment-bootstrap: $*" >&2; exit 2; }

mkdir -p "$STATE_DIR" || die "cannot create $STATE_DIR"
if [ ! -e "$RUNNER_DIR/.git" ]; then
  git -C "$MAIN_REPO" fetch --quiet origin || die "fetch failed in $MAIN_REPO"
  git -C "$MAIN_REPO" worktree prune
  git -C "$MAIN_REPO" worktree add --detach "$RUNNER_DIR" origin/main \
    || die "cannot create runner worktree $RUNNER_DIR"
else
  git -C "$RUNNER_DIR" fetch --quiet origin || die "fetch failed in $RUNNER_DIR"
  git -C "$RUNNER_DIR" checkout --quiet --force --detach origin/main \
    || die "cannot check out origin/main in $RUNNER_DIR"
fi
NIGHTLY="$RUNNER_DIR/ops/experiment-nightly.sh"
[ -f "$NIGHTLY" ] || die "$NIGHTLY missing at origin/main"
exec /bin/sh "$NIGHTLY" "$@"
