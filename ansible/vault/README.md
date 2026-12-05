# ansible/vault/

Ansible Vault encrypted secrets for the altoguarda trading stack.

## secrets.yml

Encrypted with AES256 (`ansible-vault`, vault ID: default).  
Safe to commit — the vault password is stored separately.

Contains the 7 base secrets required for ORB deployment:

| Ansible variable | Podman secret registered |
|-----------------|------------------------|
| `vault_db_admin_password` | `alpharadar-basic-observe-postgres-password` |
| `vault_executor_db_password` | `alt-paper-executor-db` |
| `vault_reader_db_password` | `alt-paper-reader-db` |
| `vault_alpaca_key_id` | `alpharadar-paper-conformance-alpaca-key-id` |
| `vault_alpaca_secret_key` | `alpharadar-paper-conformance-alpaca-secret-key` |
| `vault_alpaca_account_number` | `alpharadar-paper-conformance-alpaca-expected-account-number` |
| `vault_agent_api_key` | `alpharadar-strategy-shadow-hermes-api-key` |

The 6 `altoguarda-*-env` secrets (db-env, api-env, worker-env, reader-env,
pgpassword-env, agi-runtime-env) are kube-managed — `kube/apply.sh` recreates
them from the 7 base secrets above on every deploy.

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
