# ALT-ORB-01 Deployment

This is the authoritative deployment reference. There is **one** deploy path per
platform, both run by an operator against images CI has already built and published
to GHCR. CI never deploys.

| Platform | Playbook | Manifests |
|---|---|---|
| Podman host (Linux VM, or a Mac with a Podman VM) | `ansible/deploy.yml` | `kube/*.yaml` (run as pods) |
| Kubernetes | `ansible/deploy-k8s.yml` | `kube/k8s/` (generated from `kube/*.yaml`) |

Both share the same guarantees: preflight before any change, pinned and signed images,
credentials only from the encrypted vault, a backup before migrations, idempotent
converge, and post-deploy verification. Every service, including the Hermes agent,
runs in its own container (its own pod on Podman, its own Deployment on Kubernetes).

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
     -e hermes_image=docker.io/nousresearch/hermes-agent@sha256:<digest> \
     -e prometheus_image=docker.io/prom/prometheus@sha256:<digest> \
     -e alertmanager_image=docker.io/prom/alertmanager@sha256:<digest> \
     -e ui_image=ghcr.io/rrbanda/alt-ui@sha256:<digest>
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
  - pinned-digest checks for the paper, alt-agi, hermes, prometheus and alertmanager images;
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
  (DuckDB), `hermes-data` (Hermes state), `prometheus-data` and `alertmanager-data` are kept. Housekeeping removes only dangling anonymous (64-hex) volumes,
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

Nine pods are started with `podman kube play` from `kube/*.yaml`:

| Pod | Image | Port |
|---|---|---|
| `db` | `postgres:16-alpine` (volume `altoguarda-paper-data`) | internal 5432 |
| `api` | paper image, `CMD api`; init container `setup-db` runs migrations and DB roles | 18849 |
| `orb-worker` | paper image, `CMD orb-worker` | — |
| `alt-backend-reader` | `alt-backend-reader` | 18851 |
| `alt-agi` | alt-agi image (volume `alt-agi-data`) | 8090 |
| `db-maintenance` | `postgres:16-alpine`: nightly backup, weekly retention | — |
| `hermes` | `nousresearch/hermes-agent` (volume `hermes-data`): agent tier | internal 8642 only |
| `prometheus` | `prom/prometheus` (volume `prometheus-data`): scrape + alert rules | 127.0.0.1:18854 (UI) |
| `alertmanager` | `prom/alertmanager` (volume `alertmanager-data`): routes alerts to alt-agi | internal 9093 only |

Networks: `altoguarda-paper` (db, api, worker, reader, db-maintenance) and
`intelligence-bridge` (alt-agi, hermes, prometheus, alertmanager, db-maintenance and the
service pods). Rendered per-pod manifests live in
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

## Kubernetes

```bash
ansible-playbook -i ansible/inventory.ini ansible/deploy-k8s.yml \
  --vault-password-file ~/.altoguarda-vault-pass \
  -e kube_context=<context> \
  -e paper_image=ghcr.io/rrbanda/alt-backend-paper@sha256:<digest> \
  -e reader_image=ghcr.io/rrbanda/alt-backend-reader@sha256:<digest> \
  -e agi_image=ghcr.io/rrbanda/alt-agi@sha256:<digest> \
  -e hermes_image=docker.io/nousresearch/hermes-agent@sha256:<digest>
```

Use the tagged multi-arch **index** digest for each GHCR image, i.e. the package
version that has tags. Per-platform manifests are not attested.

- **Manifests:**
  - `kube/k8s/base/generated.yaml` is produced from the Podman pod specs by
    `python scripts/gen_k8s.py`. A test fails if it is stale, so the two platforms
    cannot drift. Never edit it by hand.
  - Each pod becomes a single-replica `Recreate` Deployment plus a Service with the
    pod's hostname.
  - Every pod gets `enableServiceLinks: false`, the `RuntimeDefault` seccomp profile
    and the `ghcr-pull` pull secret.
- **Kubernetes-only objects** (`kube/k8s/base/`):
  - the namespace (Pod Security `baseline` enforced, `restricted` warned);
  - default-deny NetworkPolicies with explicit allows (see the header of
    `networkpolicies.yaml`);
  - the `orb-db-backup` CronJob (daily 22:30 UTC) and `orb-db-retention` CronJob
    (Sundays 22:45 UTC);
  - the `altoguarda-backups` volume claim;
  - an orb-worker PodDisruptionBudget, so node drains are deliberate and happen
    off-hours.
- **What the play does:**
  - It renders a temporary overlay in `~/.altoguarda/k8s/<context>/` that pins the
    digests. It adds a secret-hash annotation per Deployment, so a rotated credential
    rolls exactly the pods that use it.
  - It applies only when `kubectl diff` reports a change.
  - Before any change to db or api, it runs the backup CronJob as a one-off job.
  - It waits for every rollout, then verifies images, worker metrics and the schema.
- **Private images:** the reader and alt-agi packages are private.
  - Set `vault_registry_username` / `vault_registry_token` (a token with
    `read:packages`); they become the `ghcr-pull` Secret.
  - Provenance checks use a temporary credential built from the operator's `gh`
    login, deleted after use.
- **Monitoring** (optional; needs the Prometheus Operator; the Podman monitoring pods
  are not converted): `-e enable_monitoring=true`
  adds ServiceMonitors for orb-worker (`:9108`) and api, the alert rules and an
  AlertmanagerConfig that posts to `vault_k8s_alertmanager_webhook_url` (alt-agi
  `POST /v1/ops/alerts/webhook`, bearer = the `monitoring` token; not
  `vault_alert_webhook_url`, which is the workers' `/alerts/worker` URL).
- **Single worker:** the orb-worker also holds a Postgres advisory lock. A second
  worker (rollout overlap, stuck pod) waits instead of trading, and a worker that
  loses the lock stops trading and exits.

## Alerting and monitoring (Podman)

Everything runs in containers; nothing depends on the Mac host. Alerts end up in alt-agi,
which stores them and serves them to the UI dashboard (`GET /v1/ops/alerts`, active +
history; alt-agi PR "ops alerts"). Until an alt-agi build with those endpoints is
deployed, Alertmanager's deliveries fail with 404 and it keeps retrying (visible in
`alertmanager_notifications_failed_total`); nothing else is affected.

```
orb-worker:9108 ─┐
api:8000 ────────┼─ scrape 30s ─► prometheus ─► alertmanager ─► alt-agi POST /v1/ops/alerts/webhook
alt-agi:8090 ────┘  (bearer: monitoring)        (bearer: monitoring, firing + resolved)
orb-worker, db-maintenance critical events ───────────────────► alt-agi POST /v1/ops/alerts/worker
```

- **Pods** (`kube/prometheus.yaml`, `kube/alertmanager.yaml`, config in
  `kube/monitoring-configmap.yaml`): official images pinned by digest, one container
  each, non-root, read-only root fs, exec `wget` liveness probes (busybox `wget` ships in
  both images; no curl). Both join `intelligence-bridge` only. Prometheus keeps 15 days
  (capped at 1.5 GB) on `prometheus-data`; its read-only UI/API is on `127.0.0.1:18854`
  (no lifecycle/admin API). Alertmanager has no host port (its API is unauthenticated
  and reachable only on the bridge) and runs single-instance (gossip off).
- **Rules:** `alt-agi.rules.yml` (24 rules, vendored verbatim from alt-agi
  `deploy/alerts/alt-agi.rules.yml`, sha256 pinned in `tests/test_deploy_config.py`, which
  also compares it with a sibling alt-agi checkout), `orb-worker.rules.yml` (the
  `orb.worker` + `orb.api` groups of `kube/k8s/components/monitoring/orb-alerts.yaml`;
  `orb.backup` needs kube-state-metrics and is Kubernetes-only, on Podman db-maintenance
  posts failed backups to the webhook and every deploy asserts a backup within 26 h),
  and `monitoring.rules.yml` (`Watchdog`, `ScrapeTargetDown`).
- **Credentials:** the `monitoring` alt-agi principal (`vault_alt_agi_token_monitoring`,
  scopes `["write"]`, environments `["paper"]`, confined by alt-agi to the alert
  webhook). alt-agi gets only its digest; the plaintext is in pod secret
  `altoguarda-monitoring-env`, mounted as a file into both pods (podman materialises it
  as a volume of the same name inside the VM; it is refreshed on every recreate).
- **Routing:** `group_by: [alertname]`, `repeat_interval: 4h`, resolved notifications on.
- **Dead-man's switch:** `Watchdog` always fires and is re-sent every ~5 min. alt-agi
  tracks its receipts and reports "monitoring down" through its API when none arrived for
  more than 10 minutes, so a dead Prometheus or Alertmanager is noticed.
- **Worker events:** set `vault_alert_webhook_url` to
  `http://alt-agi:8090/v1/ops/alerts/worker` (Slack-compatible JSON from orb-worker and
  db-maintenance; db-maintenance joins `intelligence-bridge` for this). Both authenticate
  with a bearer: orb-worker sends its own `ALT_AGI_API_TOKEN` (`orb-worker` principal) to
  a same-origin URL (#62); db-maintenance sends `ALT_AGI_ALERT_TOKEN` from
  `altoguarda-maintenance-env` (`db-maintenance` principal, `vault_alt_agi_token_db_maintenance`,
  scopes `["write"]`, environments `["paper"]`). alt-agi accepts only the principals in
  `ALT_AGI_WORKER_ALERT_PRINCIPALS` (`orb-worker,db-maintenance`, `kube/agi-configmap.yaml`).
  Changing the URL recreates orb-worker and db-maintenance (deploy outside market hours).
- **Alertmanager API is unauthenticated** on `intelligence-bridge` (no host port). This
  is accepted: only the stack's own pods share that network, and Hermes, the only LLM on
  it, has no HTTP/terminal tools (MCP tools only), so nothing untrusted can silence or
  inject alerts through it.
- **Minimum alt-agi build:** deploy monitoring only with an alt-agi image at or after
  commit `0a373c9` (rrbanda/alt-agi), the build that confines the `monitoring` principal
  to the alert endpoints and accepts `db-maintenance` worker alerts. Older builds treat
  `monitoring` as an ordinary paper-scoped write principal. `deploy.yml` requires a
  digest-pinned `agi_image` but cannot check its age: verify the digest's source commit
  (`gh attestation verify` / the image's `org.opencontainers.image.revision` label)
  before deploying.
- **Images** (resolved 2026-12-17 from Docker Hub with
  `skopeo inspect --raw docker://docker.io/prom/<name>:<tag> | shasum -a 256`, multi-arch
  index digests, no pull):
  - Prometheus v3.17.0: `docker.io/prom/prometheus@sha256:a6f2ddb4d32d78318cb4b13444db5bc15121785be19b74599ae1067a9a20761c`
  - Alertmanager v0.35.1: `docker.io/prom/alertmanager@sha256:4e3d029e69c7f61dd53a2b31a3dc427a2b81736cffca185c0854075e07969e36`

  Third-party images: not attested; the digest pin is the control.
- **Validate config changes** with the tools in the pinned images, e.g.
  `promtool check rules` / `amtool check-config` (`tests/test_deploy_config.py` runs
  promtool when it is installed).
- **Footprint:** requests 120m CPU / 320 MiB, limits 1.5 CPU / 1.25 GiB; disk ≤ ~1.5 GB
  (`prometheus-data`, 2 Gi claim) + a few MB (`alertmanager-data`).

Check it after a deploy:

```bash
podman exec prometheus-prometheus wget -qO- 'http://127.0.0.1:9090/api/v1/targets?state=active' \
  | python3 -c 'import json,sys; [print(t["labels"]["job"], t["health"], t["lastError"]) for t in json.load(sys.stdin)["data"]["activeTargets"]]'
podman exec alertmanager-alertmanager wget -qO- http://127.0.0.1:9093/metrics \
  | grep 'alertmanager_notifications.*webhook'
```

**Kubernetes:** the Prometheus Operator component (`-e enable_monitoring=true`, below)
replaces these pods; `scripts/gen_k8s.py` does not convert them.

## Off-host backups

Set `vault_backup_s3_bucket` (plus `vault_backup_s3_access_key_id`,
`vault_backup_s3_secret_access_key`, and optionally `vault_backup_s3_endpoint`,
`vault_backup_s3_region` and `vault_backup_s3_prefix`) for any S3-compatible store.

- **Podman:** the db-maintenance pod's `offsite` sidecar syncs the dumps every 10
  minutes.
- **Kubernetes:** the backup job uploads each new dump.
- **Unset:** backups stay local only.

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
| `docker.io/prom/prometheus`, `docker.io/prom/alertmanager` | Prometheus project (third party; pinned by digest, not attested) | prometheus, alertmanager |

`compose.dev.yaml` starts a disposable PostgreSQL for local development and
integration tests. It is not a deploy path.
