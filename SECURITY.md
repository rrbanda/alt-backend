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

Operations live in the private repo rrbanda/alt-infra, and so do the procedures. See its
`ops/SECURITY-OPERATIONS.md` for where credentials are stored (one encrypted vault rendered
into podman secrets), how to rotate them, and the verified network isolation.

What this code relies on:

- **Never hard-code or log credentials.** At runtime the app reads them only from the
  environment and podman secrets that the deploy injects (`app/config.py`). No credential is
  ever baked into an image.
- **In development,** copy `.env.example` to `.env` (gitignored) and never commit it. The
  `.gitignore` excludes every `*.env*` file except the `.example` templates.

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

The deployed network layout and its known limits are documented and verified in
rrbanda/alt-infra `ops/SECURITY-OPERATIONS.md`.

---

## Reporting a vulnerability

If you discover a security vulnerability in this repository:

1. **Do not open a public GitHub issue.** This would expose the vulnerability before it can be fixed.
2. Email a description of the issue to the repository owner via the contact information on their GitHub profile.
3. Include: the affected component, steps to reproduce, potential impact, and any suggested fix.
4. Expect an acknowledgment within 48 hours and a resolution timeline within 7 days for critical issues.

We follow a coordinated disclosure policy. We will credit reporters in the CHANGELOG unless they prefer to remain anonymous.
