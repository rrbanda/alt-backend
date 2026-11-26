# Linux Paper handoff: one authoritative database

AR-004, BT1/BT3. Preserve the same approved ARM64 #34 OCI image, account,
schema, stop generation, grant, receipts and ledger. The portable Compose file
is currently for disconnected qualification. Its `executor` intentionally
exits before broker access. Do not open its network or use operating broker
secrets to work around this gate.

## Qualification environment

Use the current Podman connection on macOS or a compatible Linux host. No
separate server or SSH session is needed. Verify image config digest **and** OCI manifest
before supplying credentials; a tag, Compose environment variable or a
healthy API does not attest the image. `Containerfile.paper` bakes in the
application, dependencies and service entrypoints. No application source
is bind-mounted from the host. For the current architecture use
`podman build -f Containerfile.paper -t localhost/altoguarda-paper:portable .`.
For a portable index use `sh ops/portable/build-images.sh` with a Podman
builder supporting both platforms (native or configured binfmt emulation).
Each platform has its own image config digest; the index is not an extension
of the existing trading grant. Use secrets files accessible to Compose,
not inline values. Set `PAPER_IMAGE` to the verified image name for startup.

For an isolated restore, copy the approved OCI archive, PostgreSQL custom
dump, password-free role definitions, archive/source blobs, reference data,
incident spool and SHA256 manifest using authenticated private transport.
Keep permission `0700` on the directory and `0600` on private files; broker
keys are provisioned separately. Check the manifest on both ends. Verify
the OCI config digest against the existing grant after image load.

Use a private environment file and secrets directory **outside the checkout**.
`compose.paper.yaml` specifies the variable names. Populate every broker secret
with synthetic strings in qualification. Use separate generated database
passwords for `postgres`, reader, scanner, observer and executor. Do not
write a key into an image layer or mount the container-engine socket.

Use `docker compose` on Linux Docker or `podman compose` on Podman.
On macOS Podman, start the Podman VM before these same commands. In the
examples `PAPER_ENV` points to the private environment file.

For the locally provisioned qualification stack, the complete invocation is:

```sh
podman compose -p alt-portable-qual \
  --env-file "$HOME/.config/altoguarda/qualification.env" \
  -f compose.paper.yaml up -d --wait
```

Use the same project and env-file for `ps -a`, `logs scanner` and `stop`.
The external env-file selects the verified local repack image; it does not
contain a grant or broker key. Linux uses the same command after provisioning
its private environment, secrets, image and restored volumes. The optional
`Containerfile.paper.repack` adds only the packaged `/ops` entrypoints to an
existing single-platform application image where builder storage is limited;
that repack and the full build are distinct artifacts.

For the disconnected trading-path acceptance run on the commissioned Mac,
set `REPLAY_DUMP` to the preserved pre-#33 (November 25 morning) fixture
backup, `REPLAY_ARCHIVE` to the restored provider archive directory and
`PAPER_IMAGE` to the loaded qualification image. Run:

```sh
sh ops/portable/replay-lifecycle.sh
```

This creates a temporary isolated DB container, restores and migrates no
production data in place, binds a fixture-only consent to the inspected
image, runs the existing locked scanner, and exercises the worker's risk
and transport paths. An authenticated production session is never used.
Acceptance requires the archived zero-signal session, a later synthetic
qualifier, one committed entry despite a lost broker acknowledgement,
confirmed native stop/target in the mock exchange, pause/stop-safe recovery,
exit and provisional P&L. The test fails on missing or duplicate claims.
Only the qualification run mounts tests; the runtime has no source mount.

For transfer, copy the multi-platform OCI layout/archive through a private
artifact store. For example, with a trusted local archive:

```sh
skopeo copy --all oci-archive:altoguarda-paper.oci.tar \
  docker://"$REGISTRY"/altoguarda-paper:"$RELEASE"
podman pull "$REGISTRY"/altoguarda-paper@"$EXPECTED_INDEX_DIGEST"
```

Supply that pulled digest as `PAPER_IMAGE`. The registry is not needed to
operate the locally loaded stack. Verify the OS, architecture and config
digest selected on the target. Restart was tested by restarting service
containers and rereading the dated scan from the named archive volume;
host power-cycle recovery is a separate acceptance check.

```sh
pc() { podman compose --env-file "$PAPER_ENV" -f compose.paper.yaml "$@"; }
pc config -q
pc up -d --wait db
```

Restore only to the empty **isolated** `observer` DB. First restore the original
role definitions as the fixture DBA; then `pg_restore --exit-on-error` the
custom dump with ownership and privileges intact. Verify schema
`0063_protected_legacy`. Restore the `archive`, `reference`, and `incidents`
volumes. Install `ops/portable/observer.sql` using `psql -X -1 -v ON_ERROR_STOP=1`
with `desk_id`, `native_id`, and `epoch_ref` from the independently verified
backup receipt. Install `ops/portable/scanner.sql` in a transaction. Provision
fixture SCRAM passwords to match Compose file secrets. Never make executor
a DBA or grant it consent privileges.

```sh
pc up -d --wait api scanner observer supervisor
pc ps -a
pc run --rm --no-deps supervisor doctor
pc restart observer scanner supervisor
```

The migration gate checks the pinned release schema and the single observer
binding. It does not upgrade beyond #34 or invent an epoch on an empty desk.
The doctor uses the real executor login, `standing_worker_identity.verify`
and `standing_swing.authority` in a read-only transaction. A matching
restored grant requires no Mac click. This result is not broker reconciliation.
`AWAITING_DATED_ARCHIVE` and `MARKET_CLOSED` are distinct from verified scan
receipts and observed risk minutes. Use a future eligible fixture session and
a mock broker to qualify the complete lifecycle before production takeover.

## Exclusive maintenance fence

### Wake-only supervisor (PR #40)

The supervisor has no network, database login or broker credential. Its only
mount is the dedicated wake volume, read-only. Every two seconds it can send
exactly the five-byte Unix datagram `WAKE\n`. There is no reply, order queue,
claim identifier or parameter parser. Lost wakes are harmless; repeated
wakes ask the existing worker to inspect the ledger again. A fresh receiver
owns an exclusive local socket lock. Account and market-data sockets use
different named volumes.

The `executor` entrypoint is the sole credential boundary: it serves the fixed
read projections while its worker independently checks `portable_fence` in
the pinned authoritative DB. Missing receipts keep only reads available.
Install `ops/portable/fence.sql` **only inside the fixture DB during qualification**.
Future production receipt installation and issuance are separately controlled
operator steps. Receipts/evidence are append-only, latest account receipt
wins, and app roles cannot issue them. The retirement receipt requires exact
cluster, DB OID, account, risk epoch, old and new grants and images, incident
set, new key commitment and content-addressed operator evidence. An existing
owner grant alone is insufficient. The original worker acquires its account
lease. Before each tick it checks the same lease connection and PID. Before a
durable claim and during the final prewrite check under the submission lock,
it repeats the DB fence checks. Original claim reconciliation, owner-grant,
time-window, market, risk, protection and exit predicates still apply.

For a qualification run against the restored DB, set `LEDGER_SYSTEM_ID` and
`LEDGER_DB_OID` to the **clone's** verified values and set `PAPER_IMAGE` and
`EXECUTOR_CONFIG_DIGEST` to the actual inspected candidate. Then use:

```sh
podman compose --env-file "$PAPER_ENV" -p alt-portable-qual \
  -f compose.paper.yaml -f compose.paper.wake-qualification.yaml up -d --wait
```

The overlay replaces the command on the existing credential holder; it does
not start a second one. A healthy wake loop or read socket is not evidence of
an armed writer. Rehearse positive dispatch only in the separate disconnected
fixture using `ops/portable/replay-lifecycle.sh`: it exercises the guard
twice, loses the ACK at the mock exchange and requires one claim, protection,
exit and reconciled provisional costs. Never run fixture SQL against the
operating database. The external-ledger Compose file remains verification-only.

### Existing authoritative service, read-only production verification

`compose.paper.production.yaml` is standalone. Do not layer it on top of
`compose.paper.yaml`. It has **no PostgreSQL service and no data volume**.
Its candidate joins the external ledger network, receives only the audit DB
secret, and exits after one read-only repeatable-read transaction. On the
commissioned desk, use:

```sh
podman compose --env-file "$HOME/.config/altoguarda/production-verify/ledger.env" \
  -f compose.paper.production.yaml run --rm --no-deps candidate
```

The private file pins the externally configured DNS host, port, network,
database name/OID, PG system identifier, preserved account/epoch, incumbent
grant and image, incident-set fingerprint and inspected candidate config ID.
Independently obtain these pins from the source **before** connecting the
candidate. For initial provisioning the DBA applies `ops/portable/audit-login.sql`
in one transaction with a fresh SCRAM verifier. Store its matching password
in the Compose secret file, never in the repository. The role has SELECT
only; the probe verifies its privileges and deliberately attempts the same
transaction-scoped advisory lock while the incumbent holds its session lock.
A successful competing acquisition is a failure. The observed state
`LEDGER_VERIFIED_ENTRIES_DISABLED` authorizes nothing.

### Writer exclusion and reversal

Inventory both the 30-second ranked supervisor and the dated cutover/recovery
job, their Podman owner, the operator's `paper_stack up`/launch commands, all
old named containers including rollback containers, restart policies and the
unique backend PID actually holding the lease. Privileged Podman/DB operators
remain inside the trusted administrative perimeter. Merely changing the
worker name, setting `restart: no`, or dropping a lease does not retire the
old login. Before any production transition require complete required minutes,
no unexplained orders or unknown acknowledgments, and preserved native protection.

At an approved cutover: inhibit old launchers and container restarts;
stop and verify the old writer. Block new executor logins, drain all
existing executor DB sessions, verify lease absence, and ensure **every**
route available to the retired worker requires the retired credential.
Account specifically for PostgreSQL `trust` rules on loopback and Unix
sockets. Issue a distinct restricted executor credential to the approved
replacement only. Retire or isolate prior broker-writing access, including
old containers with it mounted. Confirm the old DB credential cannot log
in and fresh broker reconciliation still passes before releasing the fence.
Never copy a grant or set `disabled_at` back to NULL.

`ops/portable/rehearse_fence.py` checks NOLOGIN, drain, rotated SCRAM,
mutual exclusion and reverse rotation on an isolated fixture. It requires
a dedicated `fence_test` DB, a trusted fixture admin socket, authenticated
loopback TCP, and no outbound route. This is **database-level** evidence,
not proof of broker credential isolation or production rollout. For rollback,
repeat the exclusion steps in reverse with a *fresh* credential and an
explicitly valid release grant. Never revive a retired credential.

1. Verify the destination hardware, backups, restore, secrets isolation,
   restart and broker-lifecycle qualification. Schedule a session-closed
   window; require complete minutes and reconciled account commitments.
   An unknown acknowledgement blocks the move; recover from the broker
   with the original client ID. Never replay the intent.
2. Disable every mechanism that could restart the source writer. Observe
   process termination, release of the account lease and loss of source
   broker-write access. Keep the grant intact: stopping infrastructure is
   distinct from revoking trading authority. Record these independent facts.
3. Quiesce **all** source ledger writers (not only the executor); fence
   connections, take a final consistent backup and prevent source DB writes
   and automatic restart. In isolation check the final restore, not the
   earlier rehearsal backup. Do not permit a restored DB to act as production
   while the source remains writable.
4. Start the destination without entry capability. Verify persisted receipt,
   exact image and runtime, account, epoch, full minutes, all incidents,
   unresolved claims, cash, positions, orders, fills, fees and protection.
   Verify the next-session archive consumer and schedule. Verify the source
   cannot resume on reboot.
5. Only after the runtime-specific fence has passed independent
   qualification, start the sole production executor. Require exactly one
   granted lease and an independently evidenced readiness receipt. Powering
   down a Mac stops services hosted on that Mac. Restart policies apply once
   the container runtime is running again; no application GUI is involved.

For rollback, disable and isolate the destination first. Reconcile the
broker, including any claim with unknown outcome. Move the **latest**
authoritative ledger back under the reverse fence and reconcile again before
the old writer can start. Never restore an older database to erase a claim,
bring back a grant, or create a second authoritative cluster.
