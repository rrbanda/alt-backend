#!/bin/sh
# Propose an exported calibration record to rrbanda/alt-data as a PR (never merged here).
#   ops/calibration-pr.sh <alt-data checkout> <dir holding C-<date>-entry-slippage.yaml> <python>
# Called by ops/experiment-nightly.sh on Fridays. Idempotent: no-op when the record is
# already on alt-data main or its branch already exists. The record is validated with
# alt-data's own validator before anything is committed. Uses a temporary worktree, so the
# operator's alt-data checkout is never modified.
set -eu
DATA_DIR="$1"; SRC="$2"; PY="$3"
# absolute interpreter path: the validator runs from inside the temporary worktree
case "$PY" in /*) ;; */*) PY="$(cd "$(dirname "$PY")" && pwd)/$(basename "$PY")" ;; esac

f="$(ls "$SRC"/C-*-entry-slippage.yaml 2>/dev/null | head -n 1 || true)"
[ -n "$f" ] || { echo "calibration-pr: no record to propose"; exit 0; }
name="$(basename "$f")"; id="${name%.yaml}"; branch="calibration/$id"

git -C "$DATA_DIR" fetch --quiet origin
if git -C "$DATA_DIR" cat-file -e "origin/main:calibration/$name" 2>/dev/null; then
  echo "calibration-pr: $name already on alt-data main"; exit 0
fi
if git -C "$DATA_DIR" ls-remote --exit-code --heads origin "$branch" >/dev/null 2>&1; then
  echo "calibration-pr: branch $branch already proposed"; exit 0
fi

wt="$(mktemp -d)"
cleanup() { git -C "$DATA_DIR" worktree remove --force "$wt" >/dev/null 2>&1 || true; }
trap cleanup EXIT
git -C "$DATA_DIR" worktree add --quiet -B "$branch" "$wt" origin/main
cp "$f" "$wt/calibration/$name"
(cd "$wt" && "$PY" scripts/validate.py)          # refuses an invalid record
git -C "$wt" add "calibration/$name"
git -C "$wt" commit --quiet -m "calibration: $id (automated weekly export, provisional)"
git -C "$wt" push --quiet -u origin "$branch"
gh pr create --repo rrbanda/alt-data --base main --head "$branch" \
  --title "calibration: $id (weekly export)" \
  --body "Automated weekly entry-slippage export from live paper fills (alt-backend \`backtest.cli calibration-export\`, read-only DB). Status **provisional**: merging records the measurement; adopting a segment into the backtest cost model is a separate reviewed change, only for segments marked \`adoptable\` (n >= 100). Validated with \`scripts/validate.py\`. Never merged automatically."
echo "calibration-pr: proposed $branch"
