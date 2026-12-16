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
define one token per principal; `ansible/preflight.yml` (run before teardown in CI)
and `ansible/deploy.yml` fail fast if any is missing or not a URL-safe token
matching `^[A-Za-z0-9_-]{32,}$`.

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
The podman secret names are the ones `kube/apply.sh` uses, so both deploy paths
share the same tokens.

Add them (once) — do not commit plaintext; the file stays encrypted:

```bash
# Generate one value per principal (each command prints a fresh 43-char token)
python3 -c 'import secrets; print(secrets.token_urlsafe(32))'

ansible-vault edit \
  --vault-password-file ~/.altoguarda-vault-pass \
  ansible/vault/secrets.yml
# then add, one fresh value each:
#   vault_alt_agi_token_pipeline: "<token>"
#   vault_alt_agi_token_orb_worker: "<token>"
#   vault_alt_agi_token_api: "<token>"
#   vault_alt_agi_token_reader: "<token>"
#   vault_alt_agi_token_alt_ui: "<token>"
#   vault_alt_agi_token_hermes: "<token>"
#   vault_alt_agi_token_operator: "<token>"
```

To keep tokens that `kube/apply.sh` already generated on this Mac (so alt-ui and
Hermes need no reconfiguration), paste each existing value into the vault instead
of generating a new one: `podman secret inspect --showsecret --format
'{{.SecretData}}' alt-agi-token-<name>` (run it locally; do not paste the output
anywhere else). Otherwise the next deploy replaces the podman secrets with the
vault values, and alt-ui / Hermes must be given the new `alt-ui` / `hermes` tokens.

**Rotate one principal:** replace its value with `ansible-vault edit`, redeploy
(`deploy.yml` re-registers `alt-agi-token-<name>` with `force: true` and re-renders
the digests), then hand the new token to that consumer (alt-ui, Hermes, operator).

The 6 `altoguarda-*-env` secrets (db-env, api-env, worker-env, reader-env,
pgpassword-env, agi-runtime-env) are kube-managed — `kube/apply.sh` and
`ansible/deploy.yml` recreate them on every deploy.

## Vault password

The vault password is stored in `~/.altoguarda-vault-pass` on each Mac.

For CI (GitHub Actions self-hosted runner):
1. Add a repository secret named `ANSIBLE_VAULT_PASSWORD`
2. Value: contents of `~/.altoguarda-vault-pass` on your Mac
3. The deploy workflow writes it to a temp file at runtime

## Rotating secrets

```bash
# 1. Decrypt, edit, re-encrypt
ansible-vault edit \
  --vault-password-file ~/.altoguarda-vault-pass \
  ansible/vault/secrets.yml

# 2. Run deploy to register updated secrets as podman secrets
ansible-playbook -i ansible/inventory.ini ansible/deploy.yml \
  --vault-password-file ~/.altoguarda-vault-pass \
  -e "paper_image=..." -e "repo_dir=$(pwd)"
```

## Adding a new secret

```bash
# 1. Decrypt and add the new variable
ansible-vault edit \
  --vault-password-file ~/.altoguarda-vault-pass \
  ansible/vault/secrets.yml

# 2. Add an entry in ansible/deploy.yml under "Register secrets from vault"
# 3. Add the secret name to ansible/setup.yml required_secrets list
```
