# ansible/vault/

Ansible Vault encrypted secrets for the altoguarda trading stack.

## secrets.yml

Encrypted with AES256 (`ansible-vault`, vault ID: default).  
Safe to commit — the vault password is stored separately.

Contains the 7 base secrets required for ORB deployment (plus the 7 scoped alt-agi
tokens described below):

| Ansible variable | Podman secret registered |
|-----------------|------------------------|
| `vault_db_admin_password` | `alpharadar-basic-observe-postgres-password` |
| `vault_executor_db_password` | `alt-paper-executor-db` |
| `vault_reader_db_password` | `alt-paper-reader-db` |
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
| `vault_alt_agi_token_hermes` | `hermes` | write | Hermes / alt-agi MCP server (configured by hand) | `alt-agi-token-hermes` |
| `vault_alt_agi_token_operator` | `operator` | admin | humans only — never injected into a pod | `alt-agi-token-operator` |

alt-agi itself receives only the SHA-256 digests (`ALT_AGI_API_TOKENS`, built by
`templates/kube-secrets.yml.j2`) plus `ALT_AGI_DETERMINISTIC_PRODUCERS=pipeline`.
All seven are already in the vault (copied from the podman secrets on 2026-12-16, same
values, so alt-ui and Hermes did not need reconfiguring).

To add a new principal, generate a value (`python3 -c 'import secrets;
print(secrets.token_urlsafe(32))'`), add it with `ansible-vault edit`, and add it to
`ansible/vars/agi_tokens.yml` and `templates/kube-secrets.yml.j2`.

**Rotate one principal:** replace its value with `ansible-vault edit` and re-run
`deploy.yml`. It rewrites `alt-agi-token-<name>` and the digest list, and recreates the
pods that use them. Then hand the new token to that consumer (alt-ui, Hermes, operator).

The 6 `altoguarda-*-env` secrets (db-env, api-env, worker-env, reader-env,
pgpassword-env, agi-runtime-env) are rendered from the vault by `deploy.yml` in memory
and rewritten only when their content changes.

### Optional

| Ansible variable | Used for |
|---|---|
| `vault_alert_webhook_url` | Critical-event webhook (Slack-compatible JSON): session crash, lost worker lock, stale reconciliation, failed backup/retention. Unset or empty disables it. Delivered only in `altoguarda-worker-env`, so changing it recreates orb-worker and db-maintenance, never the database. |
| `vault_backup_s3_*` | Off-host backup upload (see `ops/DEPLOYMENT.md`). Unset disables it. |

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
  -e agi_image=ghcr.io/rrbanda/alt-agi@sha256:<digest>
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
