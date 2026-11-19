# alt-backend

Backend implementation for the AlphaRadar trading platform. Remote: `https://github.com/rrbanda/alt-backend.git`.

Requirements and skills live in `alpharadar-intelligence`. Read [AGENTS.md](https://github.com/rrbanda/alpharadar-intelligence/blob/main/AGENTS.md) before making changes.

Task map: [docs/wp1/README.md](docs/wp1/README.md)

## Review remediation and operating boundary

For AR-002–005 and WP01/05/06, backend reads require a short-lived desk Bearer
assertion signed with the configured `NEXTAUTH_SECRET` (HS256), containing
`iss`, `aud`, `sub`, `iat`, `exp`, deployment `scope` and `mode`. Configure
`DESK_ISSUER`, `DESK_AUDIENCE`, `OWNER_SUBJECT`, `INSTALLATION_ID`,
`ENVIRONMENT` and `TRADING_MODE` together. V1 is one enrolled owner per isolated
deployment. The agent key is a briefing-publication credential only.

Migrations 0003–0004 add immutable ticket claim bindings and source-specific
payroll revisions. Exact authorized dispatch is exercised in a test installation
with an enrolled test signer and offline adapter. Real broker writes remain
disabled. Unknown orders keep their reservation; an acknowledgment does not
establish a fill. Payroll matching requires a complete employee batch, effective
election and matching amounts for each fund, not merely the correct deposit total.

Unavailable scan, ticket preparation, positions, unqualified broker, statement
matching and other unfinished operations return an explicit unavailable/blocked
result. Route presence is not evidence of functional completion or full wire
compatibility. Production feeds, account qualification, actual paper/live
conformance and E01–E09 still require independent evidence.

---

## Runtime configuration (AR-000)

Copy [`.env.example`](.env.example) to `.env` in the repository root, set a local
PostgreSQL password, and fill in the identity and Alpaca settings for authenticated
reads. `.env` is ignored by Git and excluded from image builds. The native process
reads exported environment variables first, then `.env`, then typed defaults.
The API, background worker, and Alembic share the same database settings.
`DATABASE_URL`, when supplied, must be a full `postgresql+asyncpg://…` URL
reachable from the running process. Otherwise `POSTGRES_*` builds the URL and
escapes special characters in the password.

**Native Python**, from this directory:

```bash
docker compose up -d postgres redis
pip install -e ".[dev]"
alembic upgrade head
python -m app
```

**Containers**, using the same `.env` and image for migrations and serving:

```bash
docker compose build api
docker compose run --rm api alembic upgrade head
docker compose up -d
```

Compose passes `.env` to the API and sets the internal bind and service addresses.
Leave `DATABASE_URL` unset to use the bundled PostgreSQL in both modes. If using
nondefault published DB/Redis ports with native Python, set `POSTGRES_PORT` and
`REDIS_URL` to the matching host ports. Configure host port mappings with the
`*_PUBLISHED_PORT` variables. For a standalone image use `docker run --env-file`
with container-reachable service addresses, `API_HOST=0.0.0.0`, and a port mapping
matching `API_PORT`. Restart the process or recreate the container after changing
configuration. See [Alpaca paper setup](docs/alpaca-paper.md) for the broker binding.

## Running tests (WP01 platform suite)

```bash
# Use a local, explicitly dedicated *_test database with CREATEDB permission.
# Each DB test migrates a fresh UUID-named sibling database and drops only that sibling.
export TEST_DATABASE_URL="postgresql+asyncpg://alt:alt@localhost:5432/alt_backend_test"

# Create the test DB first
createdb -U alt alt_backend_test  # or use psql

# Run the platform suite
pytest tests/platform/ -v

# Without TEST_DATABASE_URL, database-backed tests are skipped.
```

The suite covers:
1. Missing config — liveness up, actionable routes refused
2. Liveness idempotence — zero side effects from repeated calls
3. Broker-key absence — unavailable, no mode inference
4. Migration idempotence — clean and prior-version databases
5. Flush-without-commit invisible to session B (C1, X5)
6. Committed row visible before external I/O
7. Dual lease claim → one winner, stale generation rejected
8. Write-disabled restore → zero new dispatch rows
9. Wrong-scope denial, no internal detail
10. Audit chain contiguous after rollback; missing tail detected (BT4, C4)
11. Decimal fractions 0.0025, 0.005, 0.0075 round-trip exact (BT3)

## WP-1 issue status

| Issue | Status |
|---|---|
| WP01 platform bootstrap | In progress |
| WP02–WP08 | HOLD — not yet released |
