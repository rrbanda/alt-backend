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
