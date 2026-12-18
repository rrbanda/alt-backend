# ansible/vault/

Ansible Vault encrypted secrets for the altoguarda trading stack.

## secrets.yml

Encrypted with AES256 (`ansible-vault`, vault ID: default).  
Safe to commit — the vault password is stored separately.

Contains the 7 base secrets required for ORB deployment (plus the 11 scoped alt-agi
tokens described below):

| Ansible variable | Podman secret registered |
|-----------------|------------------------|
| `vault_db_admin_password` | `alpharadar-basic-observe-postgres-password` |
| `vault_executor_db_password` | `alt-paper-executor-db` |
| `vault_reader_db_password` | `alt-paper-reader-db` |
| `vault_desk_assertion_secret` | `altoguarda-api-env` / `altoguarda-ui-env` `DESK_ASSERTION_SECRET` (alt-ui desk proxy → api owner assertions) |
| `vault_alpaca_key_id` | `alpharadar-paper-conformance-alpaca-key-id` |
| `vault_alpaca_secret_key` | `alpharadar-paper-conformance-alpaca-secret-key` |
| `vault_alpaca_account_number` | `alpharadar-paper-conformance-alpaca-expected-account-number` |
| `vault_agent_api_key` | `alpharadar-strategy-shadow-hermes-api-key` |

`vault_agent_api_key` is the alt-backend reader's inbound key (alt-agi → reader,
`ALT_AGI_BACKEND_READ_TOKEN`). It is **not** an alt-agi credential any more.

### Scoped alt-agi tokens (required since the scoped-principal model)

alt-agi authenticates each consumer with its own token and scope. The vault must
define one token per principal. `ansible/deploy.yml` fails in its preflight, before
changing anything, if any is missing or is not a URL-safe token matching
`^[A-Za-z0-9_-]{32,}$`.

| Ansible variable | Principal | Scope | Delivered to | Podman secret registered |
|---|---|---|---|---|
| `vault_alt_agi_token_pipeline` | `pipeline` | write | alt-agi (`ALT_AGI_PIPELINE_API_TOKEN`, reserved deterministic producer) | `alt-agi-token-pipeline` |
| `vault_alt_agi_token_orb_worker` | `orb-worker` | write | orb-worker `ALT_AGI_API_TOKEN` | `alt-agi-token-orb-worker` |
| `vault_alt_agi_token_api` | `api` | read | api `ALT_AGI_API_TOKEN` | `alt-agi-token-api` |
| `vault_alt_agi_token_reader` | `reader` | read | reader `ALT_AGI_API_TOKEN` | `alt-agi-token-reader` |
| `vault_alt_agi_token_alt_ui` | `alt-ui` | read | alt-ui (browser, configured by hand) | `alt-agi-token-alt-ui` |
| `vault_alt_agi_token_hermes` | `hermes` | write | hermes pod `ALT_AGI_HERMES_TOKEN` (alt-agi MCP server) | `alt-agi-token-hermes` |
| `vault_alt_agi_token_operator` | `operator` | admin | humans only — never injected into a pod | `alt-agi-token-operator` |
| `vault_alt_agi_token_issue_filer` | `issue-filer` (environments `paper`) | write | host file `~/.config/alt-agi/issue-filer.env` (`ALT_AGI_ISSUE_FILER_TOKEN`) — launchd issue filer, not a pod | `alt-agi-token-issue-filer` |
| `vault_alt_agi_token_experiment_runner` | `experiment-runner` | write | host file `~/.config/alt-backend/experiment-runner.env` (`ALT_AGI_EXPERIMENT_RUNNER_TOKEN`) — launchd backtest runner | `alt-agi-token-experiment-runner` |
| `vault_alt_agi_token_experiment_promoter` | `experiment-promoter` | write | host file `~/.config/alt-backend/experiment-runner.env` (`ALT_AGI_EXPERIMENT_PROMOTER_TOKEN`) — launchd promoter | `alt-agi-token-experiment-promoter` |
| `vault_alt_agi_token_monitoring` | `monitoring` (environments `paper`) | write — alt-agi confines it to the alert webhook (+ read for `/metrics`) | prometheus + alertmanager pods, mounted as a file from pod secret `altoguarda-monitoring-env` | `alt-agi-token-monitoring` |

alt-agi itself receives only the SHA-256 digests (`ALT_AGI_API_TOKENS`, built by
`templates/kube-secrets.yml.j2`) plus `ALT_AGI_DETERMINISTIC_PRODUCERS=pipeline`.
The first seven are already in the vault (copied from the podman secrets on 2026-12-16,
same values, so alt-ui and Hermes did not need reconfiguring).

**Host-side clients (autonomy loop).** `issue-filer`, `experiment-runner` and
`experiment-promoter` are launchd jobs on the Mac, not pods. alt-agi receives only their
digests (and `ALT_AGI_ISSUE_FILER_PRINCIPALS` / `ALT_AGI_EXPERIMENT_RUNNER_PRINCIPALS` /
`ALT_AGI_EXPERIMENT_PROMOTER_PRINCIPALS` in `kube/agi-configmap.yaml`). `deploy.yml`
writes the plaintexts, mode `0600` (directories `0700`, `no_log`, rewritten only when the
content changes), to:

- `~/.config/alt-backend/experiment-runner.env` — `ALT_AGI_EXPERIMENT_RUNNER_TOKEN`,
  `ALT_AGI_EXPERIMENT_PROMOTER_TOKEN`, `ALT_AGI_API_URL=http://127.0.0.1:8090`
- `~/.config/alt-agi/issue-filer.env` — `ALT_AGI_ISSUE_FILER_TOKEN`,
  `ALT_AGI_URL=http://127.0.0.1:8090`

Add the three values once (one `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`
each) with `ansible-vault edit`:

```
vault_alt_agi_token_issue_filer: "<generated>"
vault_alt_agi_token_experiment_runner: "<generated>"
vault_alt_agi_token_experiment_promoter: "<generated>"
```

**Monitoring principal.** Prometheus scrapes alt-agi `/metrics` (read scope; alt-agi runs
with `ALT_AGI_METRICS_PUBLIC=false`) and Alertmanager posts every alert to alt-agi
`POST /v1/ops/alerts/webhook`, both with `monitoring` (scopes `["write"]`, environments
`["paper"]`). alt-agi confines this role principal to the alert endpoints; until the
alt-agi release that does so is deployed it is an ordinary paper-scoped write principal.
Add it once (the preflight refuses to deploy without it):

```
vault_alt_agi_token_monitoring: "<generated>"
```

**db-maintenance principal.** The db-maintenance pod posts backup/retention failures to
alt-agi `POST /v1/ops/alerts/worker` as `db-maintenance` (scopes `["write"]`, environments
`["paper"]`; alt-agi `ALT_AGI_WORKER_ALERT_PRINCIPALS`). alt-agi gets only its digest; the
plaintext is only in pod secret `altoguarda-maintenance-env`. Add it once (the preflight
refuses to deploy without it):

```
vault_alt_agi_token_db_maintenance: "<generated>"
```

To add a new principal, generate a value (`python3 -c 'import secrets;
print(secrets.token_urlsafe(32))'`), add it with `ansible-vault edit`, and add it to
`ansible/vars/agi_tokens.yml` and `templates/kube-secrets.yml.j2`.

**Rotate one principal:** replace its value with `ansible-vault edit` and re-run
`deploy.yml`. It rewrites `alt-agi-token-<name>` and the digest list, and recreates the
pods that use them. Then hand the new token to that consumer (alt-ui, Hermes, operator); the host client
env files are rewritten by `deploy.yml` itself.

The `altoguarda-*-env` secrets (db-env, api-env, worker-env, reader-env,
pgpassword-env, agi-runtime-env, hermes-env, monitoring-env, maintenance-env, backup-env) are rendered from the vault by `deploy.yml` in memory
and rewritten only when their content changes.

### Optional

| Ansible variable | Used for |
|---|---|
| `vault_alert_webhook_url` | Critical-event webhook (Slack-compatible JSON): session crash, lost worker lock, stale reconciliation, failed backup/retention. Unset or empty disables it. **Set it to `http://alt-agi:8090/v1/ops/alerts/worker`** so these events land in alt-agi next to the Prometheus alerts (UI: `GET /v1/ops/alerts`); both senders reach alt-agi on `intelligence-bridge`. Both send a bearer: the worker its own `ALT_AGI_API_TOKEN` (`orb-worker`, same-origin URLs only, #62), db-maintenance `vault_alt_agi_token_db_maintenance`. Delivered only in `altoguarda-worker-env`, so changing it recreates orb-worker and db-maintenance, never the database. Not used on Kubernetes for Alertmanager (see `vault_k8s_alertmanager_webhook_url`). |
| `vault_k8s_alertmanager_webhook_url` | Kubernetes only (`-e enable_monitoring=true`): AlertmanagerConfig receiver, alt-agi `POST /v1/ops/alerts/webhook` (e.g. `http://alt-agi.altoguarda.svc:8090/v1/ops/alerts/webhook`). Alertmanager authenticates with `vault_alt_agi_token_monitoring` (Secret `altoguarda-alerting`, key `token`). Empty disables delivery. |
| `vault_backup_s3_*` | Off-host backup upload (see `ops/DEPLOYMENT.md`). Unset disables it. |

### Hermes (agent tier) credentials

The Hermes pod (`kube/hermes.yaml`) needs four more variables. `deploy.yml` checks them
in its preflight, before it changes anything, and prints only the variable names:

| Ansible variable | What it is | Format | Delivered to |
|---|---|---|---|
| `vault_hermes_api_server_key` | Hermes API server bearer key | `^[A-Za-z0-9_-]{32,}$` | hermes `API_SERVER_KEY` **and** alt-agi `ALT_AGI_AGENT_API_KEY` (same value) |
| `vault_llm_base_url` | OpenAI-compatible LLM endpoint for Hermes | `https://…` (no spaces) | hermes `LLM_BASE_URL` |
| `vault_llm_model` | Model id at that endpoint | no spaces | hermes `LLM_MODEL` |
| `vault_llm_api_key` | API key for that endpoint | no spaces | hermes `LLM_API_KEY` |

Hermes also receives `vault_alt_agi_token_hermes` as `ALT_AGI_HERMES_TOKEN`, the
write-scoped token it sends to alt-agi's `/mcp`. All of these values go into pod secret
`altoguarda-hermes-env`, and the gateway key also goes into
`altoguarda-agi-runtime-env`. Changing a value recreates only the pods that use it.

Add them (one time):

```bash
# 1. Generate the gateway key (do not echo it anywhere else)
python3 -c 'import secrets; print(secrets.token_urlsafe(32))'

# 2. Open the vault and append the four lines, then save and quit the editor
ansible-vault edit --vault-password-file ~/.altoguarda-vault-pass ansible/vault/secrets.yml
#   vault_hermes_api_server_key: "<generated value>"
#   vault_llm_base_url: "https://<openai-compatible-endpoint>/v1"
#   vault_llm_model: "<model-id>"
#   vault_llm_api_key: "<provider api key>"

# 3. Check that the names are present (prints names, not values)
ansible-vault view --vault-password-file ~/.altoguarda-vault-pass ansible/vault/secrets.yml \
  | grep -oE '^vault_(hermes_api_server_key|llm_base_url|llm_model|llm_api_key):'

# 4. Deploy (adds -e hermes_image=…@sha256:…), see ops/DEPLOYMENT.md
```

**Rotate the gateway key:** replace `vault_hermes_api_server_key` and re-run
`deploy.yml`. hermes and alt-agi are both recreated with the new value. No hand-off is
needed.

## Vault password

The vault password is stored in `~/.altoguarda-vault-pass` on each Mac.

CI never deploys, so CI does not need the vault password.

## Rotating secrets

```bash
# 1. Decrypt, edit, re-encrypt
ansible-vault edit \
  --vault-password-file ~/.altoguarda-vault-pass \
  ansible/vault/secrets.yml

# 2. Run deploy to register updated secrets as podman secrets
ansible-playbook -i ansible/inventory.ini ansible/deploy.yml \
  --vault-password-file ~/.altoguarda-vault-pass \
  -e paper_image=ghcr.io/rrbanda/alt-backend-paper@sha256:<digest> \
  -e agi_image=ghcr.io/rrbanda/alt-agi@sha256:<digest> \
  -e hermes_image=docker.io/nousresearch/hermes-agent@sha256:<digest>
```

## Adding a new secret

```bash
# 1. Decrypt and add the new variable
ansible-vault edit \
  --vault-password-file ~/.altoguarda-vault-pass \
  ansible/vault/secrets.yml

# 2. Use it: a base podman secret goes in deploy.yml "Base podman secrets"; a pod env
#    value goes in templates/kube-secrets.yml.j2 (and the pod's secretKeyRef).
```
