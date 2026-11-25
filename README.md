# alt-backend

ALT-MOM-01 is the only supported trading strategy. Household allocations, employer plans, payroll evidence, account reads and audit are separate product APIs. A backend scan selection is not a trading grant.

## Trading code map

**Container startup:** [Run the commissioned Paper desk and verify its scan-to-executor handoff](docs/container-paper-e2e.md). The guide also covers clean Compose bootstrap on a separate database.

| Stage | Authoritative implementation |
|---|---|
| Dated close inputs | `scripts.capture_momentum_session` |
| Close scheduler and ranking | `app.strategy_worker`, `app.services.session_scan`, `app.research.alt_mom` |
| Paper policy and controls | `scripts.alt_mom_admin`, `app.services.standing_grant` |
| Mechanical commissioning | `app.validation_worker`, `standing_probe`, `validation_exit_recovery` |
| Swing selection and execution | `standing_swing`, `standing_sleeve`, `app.momentum_worker.cycle`, `app.brokers.momentum_session` |
| Read projections | `app.standing_read_api`, `app.routers.paper_backend` |

[Paper operator guide](docs/headless-standing.md) · [API-first client guide](docs/api-first-client.md) · [Retirement inventory and rollback](docs/alt-mom-cleanup.md).

## Quick start

### Native Python

```bash
# 1. Start PostgreSQL and Redis
docker compose up -d postgres redis

# 2. Install (editable, includes dev extras)
pip install -e ".[dev]"

# 3. Copy and fill in config
cp .env.example .env
# Set POSTGRES_PASSWORD, INSTALLATION_ID, OWNER_SUBJECT, DESK_ASSERTION_SECRET

# 4. Apply migrations
alembic upgrade head

# 5. Start the API (port 8000)
python -m app
```

### Containers

```bash
docker compose build api
docker compose run --rm api alembic upgrade head
docker compose up -d
```

The API binds to `127.0.0.1:8000` by default. Set `PUBLISH_HOST=0.0.0.0` to expose externally.
Interactive docs: `http://localhost:8000/docs`

---

## Running tests

### Run the same suite as CI

From the repo root, use Python 3.12, `curl` on `PATH`, and a **disposable PostgreSQL 16 instance**. No Alpaca credentials, running API or trading worker are needed. The [CI workflow](.github/workflows/backend-tests.yml) installs both the development and research extras:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev,research]'
```

For a fresh local test database, start this fixture with Podman (Docker works with the same arguments). The example password is for this loopback-only disposable instance.

```bash
podman run -d --rm --name alt-backend-docs-test-db \
  -p 127.0.0.1:55432:5432 -e POSTGRES_DB=backend_ci_test \
  -e POSTGRES_USER=ci -e POSTGRES_PASSWORD=ci-local-only postgres:16
podman exec alt-backend-docs-test-db pg_isready -U ci -d backend_ci_test
```

Once `pg_isready` reports **accepting connections**, run:

```bash
export TEST_DATABASE_URL='postgresql+asyncpg://ci:ci-local-only@127.0.0.1:55432/backend_ci_test'
unset ALPACA_READ_PROBE
python -m pytest -q -ra
```

The [fixture](tests/conftest.py) accepts only a loopback `postgresql+asyncpg` URL with a database name ending in `_test`. It creates, migrates and drops sibling databases; role-isolation tests also create fixture roles. Never point it at the deployed database. If many DB tests skip, check `TEST_DATABASE_URL`. Use `python -m pytest -q tests/surface/test_curl_desk.py` for a focused HTTP contract check. When finished, `podman stop alt-backend-docs-test-db` removes the disposable container.

### Optional: verify real Alpaca Paper reads

Keep the disposable database running and `TEST_DATABASE_URL` set. In a private test process, inject `ALPACA_KEY_ID`, `ALPACA_SECRET_KEY` and `ALPACA_EXPECTED_ACCOUNT_NUMBER` from your Paper secret store. Run only the opt-in provider check:

```bash
ALPACA_READ_PROBE=1 python -m pytest -q -ra tests/provider/test_alpaca_curl.py
```

Without opt-in, this check skips. It exercises account enrollment and sync in the **fixture database** and uses **GETs at Alpaca**. A pass verifies broker reads, not order execution.

---
