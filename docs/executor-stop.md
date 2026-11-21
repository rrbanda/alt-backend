# AR-004 executor stop interlock (0048; BT1/BT3, ADR-0001/0002)

Previously the gate upsert, alert and projection update shared a transaction.
The executor deliberately has neither INSERT nor gate-status UPDATE on
`trading_gates`. The first statement failed and prevented incident evidence
from committing. Release 0048 leaves those denials in force.

A swing incident latches `executor-incidents/stops.sqlite` on the private
Podman host mount before attempting recovery. Both native transports hold a
shared journal lock through their bounded HTTP handoff. They refuse writes
if the journal is absent, corrupt, belongs to another account, or contains a
stop. A request already in flight is not reversible. The restart loop commits
the critical alert, then separately inserts a stop request. A conflict or
rollback in the second transaction cannot undo the first. If local recording
fails, the process inhibits handoff and tries the database witness directly.
Protect and back up the local volume independently of the database: loss or
restoration of *both* stores to an older state cannot be recovered by the worker.

The executor may insert only the alert and position IDs into the request
table. A non-publicly-executable trigger validates the direct executor login,
fixed installation/gate, native account, original position, standing grant,
source generation and critical alert. It can only freeze. Epoch changes use
the existing interlock. A retry of the same ID is a no-op; another incident
from an already invalidated epoch is recorded without advancing it again.
There is no local reset command. Investigate on the broker before any manual
recovery; the freeze is not liquidation.

## Disabled cutover on an existing 0047 installation

1. Preserve the old image pins, private account binding and backup, and verify
   the executor is stopped, zero grants/claims and no unmapped broker exposure.
   Follow the separate retired-observer cutover in `alt-mom-cleanup.md`.
2. As migration administrator apply `alembic upgrade 0048`, then apply
   `scripts/standing_executor_acl.sql` transactionally. Do not run the
   fresh-install bootstrap over an existing installation.
3. On a *first* installation only, create a private `executor-incidents`
   directory in the existing headless profile and call
   `app.services.incident_journal.provision(directory, verified_native_id)`
   once. On replacement, verify and reuse the persisted store; never copy
   an empty rehearsal store or regenerate one to pass preflight.
4. Recreate the executor **stopped**, mounting that directory read/write at
   `/executor-incidents` as in `scripts/local_standing_control.py`. Run
   `standing_worker_identity.verify` and `incident_journal.records` in an
   ephemeral credential-bound check, with **no worker entrypoint**. Confirm
   the gate/epoch, grants and broker records did not change. A nonempty
   journal requires reconciliation, not deletion.
5. **Rollback:** keep the executor stopped; preserve journal, alerts, epoch
   and receipts. With an empty stop table, the tested schema rollback is
   `alembic downgrade 0047`; verify the frozen gate and counts afterward.
   With any receipt the downgrade deliberately refuses. Retain 0048 and
   roll application images back **disabled**. Never run the old executor
   against an unresolved stop or discard evidence to permit downgrade.

## Regression accounting

`pytest --collect-only` baseline vs cleanup: 267 old node IDs removed (159
ticket/gateway, 86 research, 19 surface, 3 provider); two retirement-boundary
checks added: 524 passing minus 267 plus 2 = 259 passing. The 0048 direct-role
test makes 260. The optional Paper credential probe is counted separately.
Removed coverage includes superseded ALT-MOM pre-standing order forms, not
only SEC/PEAD/ORB. The retained standing allocator, two-symbol fresh-process
handoff/partial-fill/protection/exit, no-signal, pause/stop, unknown ACK, cap,
mechanical proof and bounded book-read tests exercise the supported profile.
