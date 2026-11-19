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

## Development setup

```bash
# Start PostgreSQL and Redis
docker-compose up -d postgres redis

# Install (editable)
pip install -e ".[dev]"

# Apply migrations
alembic upgrade head

# Run the API (port 8000)
uvicorn app.main:app --reload --port 8000
```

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
