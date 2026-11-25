# AR-004: operate the independent Mac risk observer

Release independently of the executor. Never stop the ranked worker to install
or test this service. This procedure neither enables trading nor migrates #35.
Use a reviewed commit reachable from merged main. Record its full SHA and the
reviewed desk API image ID. Deploy the API reader separately if needed: the
host observer calls the installed API's `account_sample`, not the checkout's.

## Provision (one time, outside a cutover)

From the backend checkout, use the independently verified private account,
desk and forward epoch receipt as `NATIVE`, `DESK`, `EPOCH`. Never select
“latest” as the install binding. Before applying DDL, verify a current DB
backup and preflight absence of both roles and `risk_capture`. Existing
objects require inspection, not replacement. Run as the installation DBA in
one transaction with bounded locks:

```sh
set -eu
: "${REV:?reviewed merged SHA}" "${API_IMAGE:?reviewed full image ID}"
: "${NATIVE:?}" "${DESK:?}" "${EPOCH:?}"
git merge-base --is-ancestor "$REV" origin/main
test "$(git rev-parse "$REV^{commit}")" = "$REV"
test "$(podman inspect alpharadar-strategy-shadow-api --format '{{.Image}}')" = "$API_IMAGE"
umask 077
R="$HOME/.local/share/alpharadar/paper-momentum/headless/minute-$REV"
mkdir -m 700 "$R"
git show "$REV:scripts/minute_observer_acl.sql" > "$R/acl.sql"
git show "$REV:scripts/local_minute_observer.py" > "$R/observer.py"
shasum -a 256 "$R/observer.py" "$R/acl.sql" > "$R/files.sha256"
podman exec -i -e PGOPTIONS='-c lock_timeout=2s -c statement_timeout=10s' \
  alpharadar-basic-observe-db psql -Xq1 -v ON_ERROR_STOP=1 -U observer observer \
  -v native_id="$NATIVE" -v desk_id="$DESK" -v epoch_ref="$EPOCH" < "$R/acl.sql"
```

## Supervise the exact reader

Generate the private LaunchAgent below, keeping the interpreter and Podman
directories fixed. The job checks source integrity and API image before each
prospective sample. `StartInterval` retries a new read after process failure;
it does not replay the failed observation. macOS must remain awake and logged
in and the local VM available. Bound permissions do not turn the Mac owner
or Podman administration into an unprivileged system identity.

```sh
export R API_IMAGE
P="$HOME/Library/LaunchAgents/local.altoguarda.minute-observer.plist"
test ! -e "$P"
export P
/opt/homebrew/bin/python3 - <<'PY'
import os, plistlib
from pathlib import Path
r = Path(os.environ["R"])
job = dict(Label="local.altoguarda.minute-observer", RunAtLoad=True, StartInterval=15,
           WorkingDirectory=str(r), ProcessType="Background",
           EnvironmentVariables=dict(PATH="/opt/homebrew/bin:/usr/bin:/bin",
                                     OBSERVER_IMAGE=os.environ["API_IMAGE"]),
           StandardOutPath=str(r/"observer.out"), StandardErrorPath=str(r/"observer.err"),
           ProgramArguments=["/bin/sh","-ec",
                '/usr/bin/shasum -a 256 -c files.sha256 >/dev/null && '
                'test "$(podman inspect alpharadar-strategy-shadow-api --format \'{{.Image}}\')" '
                '= "$OBSERVER_IMAGE" && exec /opt/homebrew/bin/python3 -IBu observer.py'])
with open(os.environ["P"],"xb") as f: plistlib.dump(job,f)
PY
plutil -lint "$P"
launchctl bootstrap "gui/$(id -u)" "$P"
```

## Acceptance and recovery

Keep the incumbent collector on. In the operating DB, verify the login has
no role memberships, raw INSERT/UPDATE/DELETE, order/grant/consent writes or
DDL rights, and that the function owner is `alt_minute_append` (NOLOGIN,
not superuser). Verify exactly one bound row. For each completed session
minute since installation compare its service log `INSERTED` or
`ALREADY_RECORDED` ID to the DB row: same desk, scope, baselineRef, native
and UTC minute. A duplicate may have another in-minute timestamp. Check *both*
this service's authenticated receipts and canonical DB coverage: the ranked
worker can otherwise mask a dead observer. Require consecutive minutes including
at least one `INSERTED` before treating it as an independently proven writer.

During overlap, just after a successful sample, restart **only** the observer
with `launchctl kickstart -k "gui/$(id -u)/local.altoguarda.minute-observer"`.
Verify fresh subsequent receipts, uninterrupted coverage on the real
exchange calendar (including early closes), unchanged epoch, and precisely
one production executor lease. Monitor through the next handoff. A missing
completed minute, source failure, image mismatch, or absent log-to-row match
blocks reliance; never backdate samples. If startup fails, inspect
`launchctl print` and the private logs, fix only the diagnosed dependency,
and repeat prospective overlap. To roll back the observer, boot out only
its LaunchAgent while incumbent capture is confirmed. Retain receipts and
history. Do not drop tables or touch the epoch, ranked grant or lease.
