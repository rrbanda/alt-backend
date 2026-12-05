# AR-002/003/004 — Paper-validation stop ordering (BT1/BT3)

Migration 0043 is for the separate gate only. Missing validation state means
disabled. No installed freeze is classified or lifted by this migration.
Approval of an exception cannot populate historical evidence. If the cause of
a freeze is unknown, an independent prospective recovery decision must identify
the exact installation row, account and generation, with an evidence digest.
The operator and the activating owner have separate responsibilities.

Each committed gate write advances the scoped epoch, even a repeated freeze.
A stop committed before final handoff makes the approval stale. If the handoff
already owns the serialization lock, the stop cannot be reported as committed
until the bounded handoff returns or times out. No transaction holds broker I/O
open: the final barrier is a PostgreSQL session lock on a dedicated connection.
The claim is already committed. A crash, timeout or failed final check cannot
rearm the approval.

The stop transaction records the claimed client IDs for reconciliation. A queued
ID is not evidence of submission, acceptance, cancellation or a fill. Look up
the native parent and children, open orders, executions and owned quantity.
An absent order on first lookup after a timeout is inconclusive. Keep monitoring
working protective exits and raise an incident for unknown or uncovered shares.
Do not cancel a group merely because the gate paused.

**Release limits:** the race tests use ordinary PostgreSQL sessions and an
in-process transport. They do not cover database failover/partition, a remote
broker accepting an in-flight request after timeout, or actual broker recovery.
A database advisory lock cannot fence the remote broker after loss of its
database session. Before wiring a real transport, verify fail-closed handling
of session loss and run the durable recovery consumer against independently
observed order states. No operational gate provenance pin is provided.
