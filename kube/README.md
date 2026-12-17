# kube/ — pod manifests for the paper trading stack

These are the single source of truth for both platforms. On Podman,
`ansible/deploy.yml` runs them as pods. For Kubernetes, `scripts/gen_k8s.py` converts
them into `k8s/base/generated.yaml` (Deployments + Services), which
`ansible/deploy-k8s.yml` deploys. These are Kubernetes-compatible manifests that `podman kube play` runs. They are deployed
**only** by `ansible/deploy.yml`, which renders the image placeholders, splits them
into one normalized file per pod, stores the pod secrets and recreates only the pods
that changed. How to deploy:
[`ops/DEPLOYMENT.md`](../ops/DEPLOYMENT.md).

| File | Purpose |
|---|---|
| `db.yaml` | PostgreSQL pod + `altoguarda-paper-data` PVC |
| `services.yaml` | api (with `setup-db` init container), orb-worker, alt-backend-reader pods. Placeholders: `PAPER_IMAGE_PLACEHOLDER`, `READER_IMAGE_PLACEHOLDER` |
| `agi.yaml` | alt-agi pod + `alt-agi-data` PVC. Placeholder: `AGI_IMAGE_PLACEHOLDER` |
| `configmap.yaml` | Non-sensitive env for db/api/worker/reader |
| `agi-configmap.yaml` | Non-sensitive env for alt-agi (incl. agent tier: `ALT_AGI_AGENT_URL=http://hermes:8642`) |
| `hermes.yaml` | Hermes agent gateway pod + `hermes-data` PVC (alt-agi agent tier; bridge network only, no host port). Placeholder: `HERMES_IMAGE_PLACEHOLDER` |
| `hermes-configmap.yaml` | Hermes profile, mounted read-only as `/opt/data/config.yaml` (copy of alt-agi `agent-profiles/hermes/altagi/config.yaml`) |
| `prometheus.yaml` | Prometheus pod + `prometheus-data` PVC (podman only): scrapes alt-agi, orb-worker, api every 30s; 15d retention; UI on `127.0.0.1:18854`. Placeholder: `PROMETHEUS_IMAGE_PLACEHOLDER` |
| `alertmanager.yaml` | Alertmanager pod + `alertmanager-data` PVC (podman only, no host port): every alert → alt-agi `POST /v1/ops/alerts/webhook`. Placeholder: `ALERTMANAGER_IMAGE_PLACEHOLDER` |
| `monitoring-configmap.yaml` | `prometheus.yml`, `alertmanager.yml`, rule files (alt-agi rules vendored verbatim, worker rules converted from `k8s/components/monitoring/orb-alerts.yaml`, Watchdog) |
| `maintenance.yaml` | `db-maintenance` pod: nightly `pg_dump` to the host backup dir (14-day rotation), weekly `orb_archive_old_sessions(90)`. Placeholder: `BACKUP_DIR_PLACEHOLDER`. Replaces the old CronJob, which `podman kube play` cannot run. |
| `alerts/` | Alert rules |

Pod secrets (`altoguarda-*-env`) come from `ansible/templates/kube-secrets.yml.j2`,
rendered from the encrypted vault. No plaintext secrets file exists in this directory.

## Pod architecture

```
┌─────────────── altoguarda-paper network ────────────────────┐
│                                                              │
│  Pod: db                   Pod: api                          │
│  └─ postgres:16-alpine      initContainer: setup-db           │
│     (port 5432)             └─ migrations + DB roles          │
│                             └─ api (port 8000→18849)          │
│                                                              │
│  Pod: orb-worker           Pod: alt-backend-reader            │
│  initContainer: wait-for-db initContainer: wait-for-db        │
│  └─ ALT-ORB-01 executor    └─ intelligence export API         │
│     (Alpaca, IEX, alt-agi)    (port 8000→18851)               │
│                                                              │
└──────────────────────────────────────────────────────────────┘
     also on: intelligence-bridge  ──→  Pod: alt-agi
                                        └─ intelligence API + pipeline + /mcp
                                           (port 8090, DuckDB on PVC)
                                              ⇅ http://hermes:8642 / http://alt-agi:8090/mcp
                                        Pod: hermes (agent tier, bridge only)
```

## Scoped alt-agi tokens

alt-agi authenticates each consumer with its **own** token and scope. Consumers read
their token from `ALT_AGI_API_TOKEN`, and each one gets a different value. The values
live in the vault (`vault_alt_agi_token_<name>`). `deploy.yml` stores each as podman
secret `alt-agi-token-<name>` and gives alt-agi only their SHA-256 digests
(`ALT_AGI_API_TOKENS`), plus `ALT_AGI_PIPELINE_API_TOKEN` and
`ALT_AGI_DETERMINISTIC_PRODUCERS=pipeline`.

| Podman secret | Principal / scope | Delivered to |
|---|---|---|
| `alt-agi-token-pipeline` | `pipeline` / write | alt-agi `ALT_AGI_PIPELINE_API_TOKEN` (reserved deterministic producer) |
| `alt-agi-token-orb-worker` | `orb-worker` / write | orb-worker `ALT_AGI_API_TOKEN` |
| `alt-agi-token-api` | `api` / read | api `ALT_AGI_API_TOKEN` |
| `alt-agi-token-reader` | `reader` / read | alt-backend-reader `ALT_AGI_API_TOKEN` |
| `alt-agi-token-alt-ui` | `alt-ui` / read | alt-ui — configure by hand (browser-exposed, so read-only) |
| `alt-agi-token-hermes` | `hermes` / write | hermes pod `ALT_AGI_HERMES_TOKEN` (alt-agi MCP server) |
| `alt-agi-token-operator` | `operator` / admin | humans only (purge, quarantine, checkpoint); never injected into a pod |
| `alt-agi-token-monitoring` | `monitoring` / write (confined by alt-agi to the alert webhook) | prometheus + alertmanager pods (file from `altoguarda-monitoring-env`) |
| `alt-agi-token-db-maintenance` | `db-maintenance` / write, paper (worker-alert sender: `POST /v1/ops/alerts/worker`) | db-maintenance pod (`ALT_AGI_ALERT_TOKEN` from `altoguarda-maintenance-env`) |

**Retrieve a token** for alt-ui, Hermes or operator use. Do this on the host and put it
straight into your own config or clipboard; never paste it into tickets or chat.

```bash
podman secret inspect --showsecret --format '{{.SecretData}}' alt-agi-token-alt-ui
```

**Rotate a token:** change it in the vault (`ansible-vault edit ansible/vault/secrets.yml`)
and re-run `deploy.yml`. The play rewrites the secret and the digest list, and recreates
the pods that use them; the old token stops working immediately. Then give the new
value to that consumer.

### Token environment restrictions

Every machine principal (`pipeline`, `orb-worker`, `api`, `reader`, `alt-ui`, `hermes`)
is limited to `["paper"]`. Reads of any other account environment return 403, and
LIVE_ACTUAL records are never returned to them. The pipeline's `public` /
PUBLIC_OBSERVATION records are exempt from environment checks, so the restriction only
blocks live-scoped writes: a compromised alt-agi pod cannot forge live "decision of
record" intelligence. `operator` (humans only) is unrestricted. If a live worker is
ever introduced, give it its own principal with `["live"]` rather than widening the
paper tokens.

## Security

- Broker secrets (Alpaca credentials) are injected **only** into the orb-worker container.
- `runtime.py` raises `BROKER_SECRET_OUTSIDE_BOUNDARY` if Alpaca env vars appear in api or reader.
- All containers: `readOnlyRootFilesystem: true`, `capabilities.drop: [ALL]`, `allowPrivilegeEscalation: false`.
- Ports are bound to `127.0.0.1` only.
