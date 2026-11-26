# AR-004: single-ledger production Podman stack

**Status:** `compose.paper.handoff.yaml` is the post-approval deployment
target. It is separate from both the disconnected qualification file and
`compose.paper.production.yaml` (read-only pre-promotion probe). The operating
desk must remain #34 until the continuity gate and approvals A and B pass.

## Release identity

Worker source `79eca1d`. OCI index:
`sha256:1f948d88bf35f765d235c6a9e1247adc84486771a9091a6823673db61ea581b6`.

| Linux platform | OCI child manifest | Image config (grant binding) |
|---|---|---|
| ARM64 | `sha256:3ad03fd902cc7cd0106a6a15203f0c9af4b7e72708b67ede36945b1751fd867e` | `sha256:7e20eda6eb959f77db472b6039d9c1c89db9726b084b4c71f5406a754d37c6d5` |
| AMD64 | `sha256:73f7026ed67333e752677b825c88d6f8f56652b6652fab60c4887dd2858d6644` | `sha256:4d70be431408ad1f0c778e92a91b012f367668d3379d7fb8edc95138cdae3709` |

Load the correct platform archive into the active Podman connection or pull
the published immutable digest. Confirm OS, architecture, manifest and config
before supplying secrets. An OCI index is not permission to transfer a grant
between architectures. Compatibility means the same application behavior, not
that the same account can have two writers.

## Configuration and secret inventory

Use an owner-controlled `0600` environment file and `0700` secret directory.
Use `PAPER_IMAGE` and `EXECUTOR_CONFIG_DIGEST` equal to the exact platform
config ID above. Set `PG_IMAGE` to the inspected PostgreSQL 16 config ID.
`LEDGER_CONTAINER` is the reserved production DB container name;
`LEDGER_SYSTEM_ID`, `LEDGER_DB_OID`, `LEDGER_ADMIN_USER`, `PAPER_ACCOUNT_ID`
and `RISK_EPOCH_REF` come from independent verification of the existing
authoritative ledger. `MANDATE_REF` is the new, actually accepted grant;
never substitute #34's grant. `API_DB_USER` must have the verified privileges
needed by the existing API routes. Do not use a superuser for the API.
`API_PORT` is loopback-only. `PAPER_EGRESS_NETWORK` is the validated egress
network for the executor/read boundary. Capture, observer and scanner remain
on the internal network; the wake supervisor has no network.

`SECRET_DIR` contains `db_admin` (migration checks only), `api_db`,
`desk_assertion` (API authentication), `scanner_db`, `observer_db`,
`executor_db` (fresh restricted writer login), and `broker_key`,
`broker_secret`, `broker_number` (executor/read boundary only). No values in
Compose or git. Recheck actual mounts and environments after creation.
The previous shared-key generation must not be used as the successor.

## State transfer, backup and approval sequence

1. Follow [shared-key maintenance](shared-paper-key-maintenance.md) and
   [exclusive ledger handoff](portable-paper-handoff.md). These contain the
   required failure and reverse-fence procedures. **A** is the bounded
   retirement decision; **B** is authorization of the exact new image, policy,
   account and epoch. Neither can be inferred from the other's receipt.
2. For the local handoff, reuse the existing PGDATA named volume by its
   external name (`DATA_VOLUME`). Copy the dated archive **including sources**,
   reference files, incident spool and private reader verifiers into external
   named volumes (`ARCHIVE_VOLUME`, `REFERENCE_VOLUME`, `INCIDENTS_VOLUME`,
   `READER_SCOPES_VOLUME`). Preserve hashes and restrictive file ownership.
   Never move or expose operating secrets in portable image layers.
3. Before touching the source, verify backup/restore, every required minute,
   current broker book and outstanding commitments. Under A only, inhibit
   all legacy restart paths, terminate writers and retire credentials.
   Quiesce **all** DB clients; take the final PostgreSQL dump and role/ACL
   backup, and record the final volume and archive manifests. Physically
   stop PostgreSQL cleanly and retire its old container **without deleting
   the volume**. Never mount a PGDATA volume into two database containers.
   Restore elsewhere only behind an equivalent exclusive source fence.
4. Verify the required schema (`0063_protected_legacy`), observer SQL,
   scanner ACL and operator-only `portable_fence` schema/receipts under
   controlled provisioning. Preserve immutable grants and stop generation.
   The Compose migration gate checks the DB system identifier, OID, schema
   and required objects. The PostgreSQL entrypoint refuses an empty or
   misbound data directory and requires SCRAM including socket and loopback.
5. Reconcile using the fresh credential before enabling any entry. Require
   complete operator evidence, grants, broker protection and the signed-off
   distribution of the replacement credential. Keep record repositories and
   parked legacy containers fenced. Health of the API or wake loop alone
   cannot establish readiness.

**Moving the same state to another Podman host.** After the approved
exclusive shutdown, make and checksum a final PostgreSQL custom dump plus
role definitions in addition to the cold PGDATA backup. For a compatible
PostgreSQL 16 physical transfer, export the *stopped* external volumes:

```sh
umask 077
mkdir -m 700 "$BACKUP"
for v in "$DATA_VOLUME" "$ARCHIVE_VOLUME" "$REFERENCE_VOLUME" \
         "$INCIDENTS_VOLUME" "$READER_SCOPES_VOLUME"; do
  podman volume export "$v" --output "$BACKUP/$v.tar" || exit 1
done
(cd "$BACKUP" && shasum -a 256 ./*.tar > SHA256SUMS)
```

Use private transport. On the destination verify `SHA256SUMS`, inspect the
image, then import **only into new empty volumes**. Refuse existing volume
names; do not overwrite the old ledger or restore while its writer could run.

```sh
(cd "$BACKUP" && shasum -a 256 -c SHA256SUMS) || exit 1
for v in "$DATA_VOLUME" "$ARCHIVE_VOLUME" "$REFERENCE_VOLUME" \
         "$INCIDENTS_VOLUME" "$READER_SCOPES_VOLUME"; do
  if podman volume exists "$v"; then exit 1; fi
  podman volume create "$v" >/dev/null &&
    podman volume import "$v" "$BACKUP/$v.tar" || exit 1
done
```

Verify ownership, archive hashes, PostgreSQL compatibility, cluster ID/OID,
schema, grants, reservations and recent claims before `up`. If physical
transfer is not supported on the destination, use an independently qualified
logical restore and a **new** verified cluster binding and handoff receipt.
Do not edit the old receipt to fit a restored cluster. On Linux
`sha256sum` can be used in place of `shasum -a 256`. Reprovision versioned
secrets separately. A second machine must never trade against an independent
copy of this ledger.

## Commands (only after the corresponding approvals)

Using the backend checkout on macOS Podman or Linux:

```sh
python3 ops/portable/handoffctl.py check --env-file "$PAPER_ENV"
python3 ops/portable/handoffctl.py up --env-file "$PAPER_ENV"
python3 ops/portable/handoffctl.py status --env-file "$PAPER_ENV"
```

`up` first checks the local image identity and existing container attachments
to the ledger volume. Its startup operation is:

```sh
podman compose --env-file "$PAPER_ENV" -p altoguarda-paper-production \
  -f compose.paper.handoff.yaml up --pull never --no-build -d --wait --wait-timeout 90
```

After startup verify exactly one authorized account lease, the actual
receiver's image, the independent risk and broker read witnesses, and the
matching scan/claim history before declaring production active. For ordinary
application failures `unless-stopped` applies once the container runtime is
available. A full host reboot has not been qualified on the operating Mac.
For an operator-initiated shutdown, quiesce entries and reconcile working
orders/protection first, then `podman compose --env-file "$PAPER_ENV" -p
altoguarda-paper-production -f compose.paper.handoff.yaml stop`. Re-run the
checked `up` for restart. Never use `down -v` for an operating desk.
