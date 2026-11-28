# alt-backend

Autonomous Paper trading backend for ALT-ORB-01 (opening range breakout) with a read-only intelligence export API.

**Active strategy:** ALT-ORB-01 — 5-minute opening range breakout, IEX real-time feed, autonomous execution via Alpaca Paper account.

**Live execution is permanently disabled.** `ALTOGUARDA_LIVE_EXECUTION_ENABLED=true` raises an error at startup.

---

## Architecture

One OCI image, multiple roles:

```
ghcr.io/rrbanda/alt-backend-paper:<sha>

  CMD: api         → FastAPI REST (port 8000)
  CMD: orb-worker  → ALT-ORB-01 trading executor
  CMD: setup-db    → alembic upgrade head + DB roles (exits)
```

Three canonical compose files:

| File | Purpose |
|------|---------|
| `compose.paper.yaml` | **Production** — full trading stack |
| `compose.dev.yaml` | Local development — fresh postgres, no credentials |
| `compose.reader.yaml` | Intelligence reader sidecar for alt-agi |

---

## Deploying (production)

**One-time setup per machine:**

```bash
# 1. Create the egress network
podman network create alpaca-egress

# 2. Export secrets from registered podman secrets
mkdir -p /path/to/secrets && chmod 700 /path/to/secrets
bash ops/scripts/export_secrets.sh /path/to/secrets
```

**Start the stack:**

```bash
PAPER_IMAGE=ghcr.io/rrbanda/alt-backend-paper@sha256:<digest> \
SECRET_DIR=/path/to/secrets \
PAPER_EGRESS_NETWORK=alpaca-egress \
ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED=true \
ALTOGUARDA_PAPER_ACCOUNT_ID=<verified-paper-account-uuid> \
podman-compose -f compose.paper.yaml up -d
```

The `setup-db` service runs once automatically: applies all 67 migrations through `0067_intelligence_attribution`, creates application DB roles, and applies grants. The API and orb-worker start after it exits cleanly.

See [`ops/DEPLOYMENT.md`](ops/DEPLOYMENT.md) for the full deployment reference.

---

## Development (local)

```bash
# Start a fresh local database
podman-compose -f compose.dev.yaml up -d

# Install (editable, includes dev extras)
pip install -e ".[dev,research]"

# Apply migrations to local DB
export TEST_DATABASE_URL=postgresql+asyncpg://orbtest:orbtest-only@127.0.0.1:15432/orb_test
alembic upgrade head

# Start the API locally
python -m app
```

---

## Running tests

```bash
# Install
pip install -e ".[dev,research]"

# Start disposable test database
podman run -d --rm --name alt-test-db \
  -p 127.0.0.1:55432:5432 \
  -e POSTGRES_DB=backend_ci_test \
  -e POSTGRES_USER=ci \
  -e POSTGRES_PASSWORD=ci-local-only \
  postgres:16

export TEST_DATABASE_URL=postgresql+asyncpg://ci:ci-local-only@127.0.0.1:55432/backend_ci_test

# Run the full suite (excluding seeded-DB integration tests)
python -m pytest -q \
  --ignore=tests/test_process_breakout_integration.py \
  --ignore=tests/test_intelligence_export_integration.py

# Stop when done
podman stop alt-test-db
```

Integration tests in `tests/test_process_breakout_integration.py` and
`tests/test_intelligence_export_integration.py` require a seeded database with specific test data. Run those locally only after seeding.

---

## CI/CD

| Workflow | Trigger | Produces |
|----------|---------|---------|
| `backend-tests.yml` | every push/PR | Unit tests + builds both images |
| `paper-release-signer.yml` | `workflow_dispatch` or via trigger | Multi-arch paper image (arm64+amd64), tested, signed, pushed to GHCR |
| `request-paper-release.yml` | push to `.github/paper-release-request` | Calls the signer automatically |
| `build-reader.yml` | push to main | Builds `alt-backend-reader` for alt-agi |

**Get a new paper image:**

```bash
date > .github/paper-release-request
git add .github/paper-release-request && git commit -m "ci: request paper release" && git push
```

---

## Strategy

ALT-ORB-01 is an intraday opening range breakout strategy:

- **Universe:** Top 30 US common stocks by ADV (IEX WebSocket limit)
- **Selection:** Top 20 by RVOL (opening volume / 14-session average)
- **Entry:** First post-finalization trade above the 09:30–09:35 range high
- **Stop:** 0.10 × ATR14 below actual fill price (static)
- **Exit:** Protective stop or EOD liquidation 15 min before close
- **Authorization:** `ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED=true` — no interactive approval

ALT-MOM-01 (momentum swing strategy) code is preserved in the repository but not active. It is not running against the Paper account.
