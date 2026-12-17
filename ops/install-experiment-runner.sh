#!/bin/sh
# Install the nightly experiment loop's launchd entry point (does NOT load it).
#   - copies ops/experiment-bootstrap.sh to $STATE_DIR/bin/ (launchd never runs a script
#     from a working copy; the bootstrap execs ops/experiment-nightly.sh from the pinned
#     origin/main runner worktree)
#   - renders ops/launchd/com.altoguarda.experiment-runner.plist with $HOME into
#     $STATE_DIR/com.altoguarda.experiment-runner.plist and prints how to load it
# Re-run after a change to experiment-bootstrap.sh or the plist template is merged.
set -eu
SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
STATE_DIR="${EXPERIMENT_STATE_DIR:-$HOME/.altoguarda/experiment-runner}"
BIN_DIR="$STATE_DIR/bin"
PLIST_OUT="$STATE_DIR/com.altoguarda.experiment-runner.plist"

mkdir -p "$BIN_DIR"
install -m 0755 "$SRC_DIR/experiment-bootstrap.sh" "$BIN_DIR/experiment-bootstrap.sh"
sed "s#/Users/CHANGE_ME#$HOME#g" "$SRC_DIR/launchd/com.altoguarda.experiment-runner.plist" \
  > "$PLIST_OUT"
if grep -q CHANGE_ME "$PLIST_OUT"; then
  echo "install-experiment-runner: CHANGE_ME left in $PLIST_OUT" >&2
  exit 1
fi
echo "installed $BIN_DIR/experiment-bootstrap.sh"
echo "rendered  $PLIST_OUT (not loaded). To enable the nightly job:"
echo "  cp $PLIST_OUT ~/Library/LaunchAgents/"
echo "  launchctl bootstrap gui/\$(id -u) ~/Library/LaunchAgents/com.altoguarda.experiment-runner.plist"
