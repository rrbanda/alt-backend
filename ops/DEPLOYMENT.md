# ALT-ORB-01 Deployment

This is the authoritative deployment reference. There is **one** deploy path:
`ansible/deploy.yml`, run by an operator against an image that CI has already
built and published to GHCR. CI never deploys.

---

## How a release goes out

```
push to main ──► CI: tests                                    (every push)
date > .github/paper-release-request; push
            ──► CI: "Request qualified Paper image"            builds, tests in the
                                                               image, signs, publishes
                                                               ghcr.io/rrbanda/alt-backend-paper@sha256:…
operator    ──► ansible-playbook ansible/deploy.yml -e paper_image=…@sha256:…
```

1. Merge to `main` and confirm CI is green.
2. Request a paper image (or `gh workflow run "Isolated Paper release signer" --ref main`):
   ```bash
   date > .github/paper-release-request
   git add .github/paper-release-request && git commit -m "ci: request paper release" && git push
   ```
3. When "Request qualified Paper image" has succeeded (~10 min), read the digest:
   ```bash
   gh api 'users/rrbanda/packages/container/alt-backend-paper/versions?per_page=1' --jq '.[0].name'
   ```
4. Deploy it (outside 07:30–16:15 ET, after the worker logs `orb_session_complete`):
   ```bash
   ansible-playbook -i ansible/inventory.ini ansible/deploy.yml \
     --vault-password-file ~/.altoguarda-vault-pass \
     -e paper_image=ghcr.io/rrbanda/alt-backend-paper@sha256:<digest> \
     -e agi_image=ghcr.io/rrbanda/alt-agi@sha256:<digest> \
     -e hermes_image=docker.io/nousresearch/hermes-agent@sha256:<digest>
   ```
   Before a real run, `--check` shows the plan without changing anything.

---

## What `deploy.yml` guarantees

- **Idempotent.** It converges the stack. Re-running with the same inputs reports
  `changed=0` and restarts nothing.
  - **What triggers a recreate:** a pod is recreated only when its manifest, its
    configmap, or a pod secret it references changed, or when it isn't running. The
    secret references are read from the pod's own `secretKeyRef`s.
  - **Per-pod:** each pod has its own rendered file, so changing the reader never
    restarts orb-worker.
  - **Normalized:** manifests are compared after parsing, so editing a comment never
    restarts anything.
  - **DB restarts:** recreating db also recreates the pods holding DB connections.
  - **alt-agi restarts:** recreating alt-agi also recreates hermes, which discovers
    alt-agi's MCP tools at startup.
- **Fails before it changes anything.** These run first, and any failure leaves the
  running stack untouched:
  - the market-hours guard (`scripts/deploy_window_guard.py`);
  - pinned-digest checks for the paper, alt-agi and hermes images;
  - **signed provenance**: the paper image must be attested by this repo's
    `paper-release-signer.yml` on `main` (`gh attestation verify`);
  - the vault token checks, the Hermes credential checks (names only are printed),
    the image pulls, and the alt-agi volume permission check.
- **Backed up before migrations.** When db or api is about to be recreated (api's
  `setup-db` runs migrations), the play first takes a verified `pg_dump` to
  `~/.altoguarda/backups/pre-deploy-*.dump`. The last 10 are kept.
- **Survives reboots.** It enables `podman-restart.service` (inside the Podman VM on
  macOS), so the pods (`restartPolicy: Always`) start at boot. On macOS it also
  installs a LaunchAgent that starts the Podman VM at login.
- **Recorded.** Every deploy that changed something appends its digests to
  `~/.altoguarda/deploy/history.log`. That file is the rollback reference.
- **Pinned images.** `paper_image`, `agi_image` and `hermes_image` must be
  `…@sha256:<digest>` (a `localhost/…` image is also accepted for agi). At the end it
  asserts the pods run exactly those images. Hermes is a third-party image, so it is
  not attested; the digest pin is the control.
- **One source of credentials.** All credentials come from the encrypted vault
  `ansible/vault/secrets.yml` (AES256). Podman secrets are written from it with
  data comparison, so unchanged values are not rewritten. Pod secrets are rendered in
  memory, never written to disk.
- **Data is never removed.** `altoguarda-paper-data` (PostgreSQL), `alt-agi-data`
  (DuckDB) and `hermes-data` (Hermes state) are kept. Housekeeping removes only dangling anonymous (64-hex) volumes,
  never other volumes on the host.

| Option | Effect |
|---|---|
| `-e reader_image=…@sha256:…` | Pin the reader (default `alt-backend-reader:latest`) |
| `-e force_market_hours=true` | Deploy inside 07:30–16:15 ET. **Restarts orb-worker mid-session.** |
| `-e force_recreate=true` | Recreate every pod even if nothing changed |
| `-e verify_provenance=false` | Skip the signed-provenance check (needs `gh`; avoid) |
| `--check` | Show the plan; change nothing |

Stop the stack: `ansible-playbook -i ansible/inventory.ini ansible/down.yml`. This
removes the pods and keeps the data volumes, images and secrets; `deploy.yml` brings
the stack back as it was.

**Rollback:** re-run `deploy.yml` with the previous digests from
`~/.altoguarda/deploy/history.log`. If a migration has to be undone as well, restore
the matching `pre-deploy-*.dump` (see below) before deploying the older image.

---

## Backups and restore

- **Scheduled:** the `db-maintenance` pod runs every night at 22:30 UTC, after the
  session. It writes `pg_dump -Fc` to `~/.altoguarda/backups/observer-<UTC>.dump`,
  checks the dump with `pg_restore --list`, keeps 14 days, and records the time in
  `LAST_SUCCESS`. On Sundays it also runs `orb_archive_old_sessions(90)` after the
  backup.
- **Before deploys:** `pre-deploy-*.dump` files, taken by `deploy.yml` before any
  db or api recreate.
- **Gate:** every deploy fails unless a backup succeeded within the last 26 hours.

The backups live on the host (`~/.altoguarda/backups`), so they survive a Podman VM
reset. Copy them off the machine for disaster recovery (Time Machine covers `~`).

Restore into the running database (stop writers first):

```bash
ansible-playbook -i ansible/inventory.ini ansible/down.yml        # keeps volumes
# start only the db (deploy.yml would also start writers), or use a scratch copy:
podman kube play ~/.altoguarda/deploy/db.yaml --configmap ~/.altoguarda/deploy/configmap.yaml --network altoguarda-paper
podman exec -i db-db sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" pg_restore -h 127.0.0.1 -U postgres \
  -d observer --clean --if-exists --no-owner' < ~/.altoguarda/backups/<file>.dump
ansible-playbook -i ansible/inventory.ini ansible/deploy.yml ... # same digests as before
```

To test a backup without touching production, restore it into a throwaway
`postgres:16-alpine` container and compare `alembic_version` and table counts.

---

## What runs

Seven pods are started with `podman kube play` from `kube/*.yaml`:

| Pod | Image | Port |
|---|---|---|
| `db` | `postgres:16-alpine` (volume `altoguarda-paper-data`) | internal 5432 |
| `api` | paper image, `CMD api`; init container `setup-db` runs migrations and DB roles | 18849 |
| `orb-worker` | paper image, `CMD orb-worker` | — |
| `alt-backend-reader` | `alt-backend-reader` | 18851 |
| `alt-agi` | alt-agi image (volume `alt-agi-data`) | 8090 |
| `db-maintenance` | `postgres:16-alpine`: nightly backup, weekly retention | — |
| `hermes` | `nousresearch/hermes-agent` (volume `hermes-data`): agent tier | internal 8642 only |

Networks: `altoguarda-paper` (db, api, worker, reader, db-maintenance) and
`intelligence-bridge` (alt-agi, hermes and the service pods). Rendered per-pod manifests live in
`~/.altoguarda/deploy/` (mode 0700); they are how the play detects changes.

### Agent tier (Hermes)

Owner mandate: alt-agi's agent tier runs in every deployment. It is advisory and off
the order path. The orb-worker never waits for it.

- **Pod:** `kube/hermes.yaml` runs `gateway run` with the Hermes API server on port
  8642. That port is reachable only on `intelligence-bridge` as `http://hermes:8642`.
  It has no host port. State (sessions, run history, `.env`) lives on the
  `hermes-data` volume at `HERMES_HOME=/opt/data`.
- **Profile:** `kube/hermes-configmap.yaml` holds the profile. It is mounted read-only
  as `/opt/data/config.yaml`. It is a copy of alt-agi's
  `agent-profiles/hermes/altagi/config.yaml`. It disables every general toolset,
  including `skills`, so Hermes reaches alt-agi only through the MCP server
  `http://alt-agi:8090/mcp` with the write-scoped `hermes` token. When you change
  `hermes_image`, check the image's config schema version (`_config_version`). The
  file is read-only, so the image cannot migrate it at boot.
- **Credentials:** these come from the vault as pod secret `altoguarda-hermes-env`:
  `vault_hermes_api_server_key`, `vault_llm_base_url`, `vault_llm_model`,
  `vault_llm_api_key` and `vault_alt_agi_token_hermes`. alt-agi gets the same gateway
  key as `ALT_AGI_AGENT_API_KEY`. See `ansible/vault/README.md`.
- **alt-agi settings** (`kube/agi-configmap.yaml`): `ALT_AGI_AGENT_URL=http://hermes:8642`,
  `ALT_AGI_MCP_ENABLED=true`, `ALT_AGI_AGENT_PRINCIPALS=hermes`,
  `ALT_AGI_AGENT_REQUIRED=true` and `ALT_AGI_PIPELINE_ENVIRONMENTS=paper`.
- **alt-agi version:** the tier is fully functional only on the alt-agi agent-tier
  build. Older builds (for example `d462c69`) ignore the settings they do not know
  (`AGENT_REQUIRED`, `PIPELINE_ENVIRONMENTS`). On those builds `AGENT_URL` and
  `MCP_ENABLED` already start the post-close debrief and serve `/mcp`. From the
  agent-tier build on, alt-agi refuses to start in production without a complete
  agent configuration.
- **Image:** read the current digest with
  `podman pull docker.io/nousresearch/hermes-agent:stable && podman image inspect --format '{{index .RepoDigests 0}}' docker.io/nousresearch/hermes-agent:stable`.
  As of 2026-12-16, `stable` (Hermes v1.0.5) is
  `docker.io/nousresearch/hermes-agent@sha256:26b503759c276c8cfee55026e47d3153226f9c82ee6d5eec9c6be4ec4e79588a`.

Live execution is permanently disabled: `ALTOGUARDA_LIVE_EXECUTION_ENABLED=true`
raises `ValueError` at config load.

---

## One-time host setup

On macOS: install Podman (`podman machine init && podman machine start`),
`ansible` with the `containers.podman` collection (`ansible-galaxy collection
install containers.podman`), and `gh` (logged in, for provenance checks). Then
place the vault password in `~/.altoguarda-vault-pass` (mode 0600). The playbook
creates the networks, podman secrets, volumes, backup directory and boot settings
itself.

The LaunchAgent starts the Podman VM at **login**. For unattended recovery after a
power loss, enable automatic login for this user (System Settings → Users & Groups)
and "Start up automatically after a power failure" (System Settings → Energy).

**Another host (prod):** add it to `ansible/inventory.ini` with
`ansible_connection=ssh` and run the same playbook. Nothing in it is specific to
this Mac apart from the inventory entry.

Vault contents and rotation: see `ansible/vault/README.md`.

---

## Verifying a deployment

The play already checks health, the running images and the schema, and prints a
summary. For deeper functional checks run
`ansible-playbook -i ansible/inventory.ini ansible/test.yml --vault-password-file ~/.altoguarda-vault-pass`.

```bash
podman ps --format '{{.Names}} {{.Image}} {{.Status}}'
podman logs --tail 20 orb-worker-orb-worker      # orb_worker_start … mode=PAPER, alpaca_connected
curl -s http://127.0.0.1:18849/api/v1/health
curl -s http://127.0.0.1:8090/health
# Hermes has no host port: probe it from inside its container
podman exec hermes-hermes /opt/hermes/.venv/bin/python3 -c \
  "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8642/health').read().decode())"
```

Verify the agent tier end to end, using alt-agi's view of it (agent-tier alt-agi build).
The operator token is in podman secret `alt-agi-token-operator`. Don't paste it into
shell history or logs:

```bash
TOKEN=$(podman secret inspect --showsecret --format '{{.SecretData}}' alt-agi-token-operator)
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8090/v1/agent/status
unset TOKEN
```

You should see the tier configured, the gateway reachable, and the schedule listed.
`GET /v1/agent/runs` lists recent runs once the first post-close run has fired.

---

## Images

| Image | Built by | Used by |
|---|---|---|
| `ghcr.io/rrbanda/alt-backend-paper` | `paper-release-signer.yml` (multi-arch, tested inside the image, signed + attested) | api, orb-worker |
| `ghcr.io/rrbanda/alt-backend-reader` | `build-reader.yml` (every push to main) | alt-backend-reader |
| `ghcr.io/rrbanda/alt-agi` | alt-agi repo CI | alt-agi |
| `docker.io/nousresearch/hermes-agent` | Nous Research (third party; pinned by digest, not attested) | hermes |

`compose.dev.yaml` starts a disposable PostgreSQL for local development and
integration tests. It is not a deploy path.
