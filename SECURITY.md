# Security Policy

## Supported versions

This repository contains a Paper-only autonomous trading backend. Only the `main` branch is actively maintained.

---

## Live execution is permanently disabled

`ALTOGUARDA_LIVE_EXECUTION_ENABLED=true` raises `ValueError` at application startup via a Pydantic `model_validator` in `app/config.py`. This check runs before any network connection is made and **cannot be bypassed at runtime** — it is not a feature flag; it is a hard compile-time invariant backed by a validator that tests assert can never be satisfied.

```python
# app/config.py — this cannot be overridden
@model_validator(mode="after")
def validate_live_constraints(self) -> Settings:
    if self.ALTOGUARDA_LIVE_EXECUTION_ENABLED:
        raise ValueError(
            "ALTOGUARDA_LIVE_EXECUTION_ENABLED must remain false "
            "— not authorized in this release"
        )
    return self
```

The test `test_live_flag_permanently_blocked` in `tests/surface/test_orb_e2e.py` asserts that this raises `ValueError`. This test must continue to pass in every PR.

---

## Secret management

### In production (deployed stack)

All credentials are stored as **podman secrets** — never as environment variable strings, `.env` files on disk, or in image layers.

| Secret | Contents |
|--------|----------|
| `alpharadar-basic-observe-postgres-password` | PostgreSQL admin password |
| `alt-paper-executor-db` | `alt_paper_executor` role password |
| `alt-paper-reader-db` | `alt_paper_reader` role password |
| `alpharadar-paper-conformance-alpaca-key-id` | Alpaca API key ID |
| `alpharadar-paper-conformance-alpaca-secret-key` | Alpaca API secret |
| `alpharadar-paper-conformance-alpaca-expected-account-number` | Alpaca account number |

The single source of credentials is the encrypted Ansible vault (`ansible/vault/secrets.yml`, AES256). `ansible/deploy.yml` writes them into the podman secret store, rendering pod secrets in memory, and podman injects them into containers at runtime. They are never written to disk in plaintext or passed through environment variables in compose files.

### In development

Use `.env.example` as a template for local development. Copy it to `.env` (which is gitignored). Never commit a `.env` file. The `.gitignore` excludes all `*.env*` files except the `.example` templates.

---

## Credential rotation

If an Alpaca API key pair is suspected compromised:

1. **Immediately revoke the key** in the Alpaca Paper dashboard under API Keys.
2. Generate a new key pair in the dashboard.
3. Update the vault (the deploy would otherwise restore the old value):
   ```bash
   ansible-vault edit --vault-password-file ~/.altoguarda-vault-pass ansible/vault/secrets.yml
   # vault_alpaca_key_id / vault_alpaca_secret_key
   ```
4. Re-run the deploy with the currently deployed digests. It rewrites the changed secrets and recreates only the pods that use them:
   ```bash
   ansible-playbook -i ansible/inventory.ini ansible/deploy.yml \
     --vault-password-file ~/.altoguarda-vault-pass \
     -e paper_image=ghcr.io/rrbanda/alt-backend-paper@sha256:<digest> \
     -e agi_image=ghcr.io/rrbanda/alt-agi@sha256:<digest>
   ```
5. Verify `alpaca_connected account=...` appears in the orb-worker log within 60 seconds.

For PostgreSQL password rotation, follow the same pattern then also update the internal DB roles:
```sql
ALTER ROLE alt_paper_executor PASSWORD 'new_password';
ALTER ROLE alt_paper_reader   PASSWORD 'new_password';
```

---

## API authentication

All non-health endpoints are protected by an `X-API-Key` header or a `Bearer` token (via `Authorization` header). The key is compared using `secrets.compare_digest()` — a constant-time comparison that prevents timing attacks.

```python
# app/routers/live.py
if not secrets.compare_digest(supplied.encode(), agent_key.encode()):
    raise HTTPException(status_code=403, ...)
```

The `AGENT_API_KEY` must be a randomly generated token of at least 32 characters. It is shared between the trading backend and the alt-agi intelligence service. It is never logged.

---

## Rate limiting

The live API enforces a sliding-window rate limit of **30 requests per 60 seconds per client IP**. This protects the Alpaca API proxy from abuse (Alpaca's own limit is 200 req/min). The rate limiter is implemented in `app/routers/live.py` as an in-process dictionary — it does not require Redis and resets on restart.

Requests that exceed the limit receive HTTP 429 with:
```json
{"error": "RATE_LIMITED", "detail": "Max 30 requests per minute"}
```

---

## Network isolation

The orb-worker and API containers communicate with Alpaca exclusively through the `alpaca-egress` podman network. The PostgreSQL container is on the internal `altoguarda-paper` network only — it has no egress. The reader API connects to the intelligence bridge network (`intelligence-bridge`) only for alt-agi communication.

No container has host-network access in production.

---

## Reporting a vulnerability

If you discover a security vulnerability in this repository:

1. **Do not open a public GitHub issue.** This would expose the vulnerability before it can be fixed.
2. Email a description of the issue to the repository owner via the contact information on their GitHub profile.
3. Include: the affected component, steps to reproduce, potential impact, and any suggested fix.
4. Expect an acknowledgment within 48 hours and a resolution timeline within 7 days for critical issues.

We follow a coordinated disclosure policy. We will credit reporters in the CHANGELOG unless they prefer to remain anonymous.
