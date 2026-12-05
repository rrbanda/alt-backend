# Contributing to alt-backend

Thank you for taking the time to contribute. This document covers everything you need to get from zero to a green CI run.

> **Scope reminder:** This repository is a Paper-only autonomous trading backend. Live execution is permanently disabled in code — `ALTOGUARDA_LIVE_EXECUTION_ENABLED=true` raises `ValueError` at startup and cannot be overridden at runtime.

---

## Table of contents

- [Prerequisites](#prerequisites)
- [Local development setup](#local-development-setup)
- [Running tests](#running-tests)
- [Code standards](#code-standards)
- [Adding a database migration](#adding-a-database-migration)
- [Pull request requirements](#pull-request-requirements)
- [Triggering a paper image build](#triggering-a-paper-image-build)
- [Repository layout](#repository-layout)

---

## Prerequisites

| Tool | Minimum version | Install |
|------|----------------|---------|
| Python | 3.12 | [python.org](https://www.python.org/downloads/) or `pyenv install 3.12` |
| Git | 2.40 | system package manager |
| Podman | 4.0 | system package manager — **not** pip |
| GitHub CLI (`gh`) | 2.40 | [cli.github.com](https://cli.github.com/) |

Verify before continuing:

```bash
python3 --version    # Python 3.12.x
git --version
podman --version
gh --version
```

You do **not** need an Alpaca account to run the unit test suite.

---

## Local development setup

### 1. Clone and create a virtual environment

```bash
git clone https://github.com/rrbanda/alt-backend.git
cd alt-backend
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
```

### 2. Install the package in editable mode with dev extras

```bash
pip install -e '.[dev,research]'
```

This installs the `app` package in editable mode plus all dev tools: `pytest`, `pytest-asyncio`, `pytest-cov`, `mypy`, `ruff`, `httpx`.

### 3. Verify the toolchain

```bash
# Linting — must pass with no errors
python -m ruff check app/

# Type checking — all 15 ORB modules must pass strict mypy
python -m mypy app/orb_*.py --ignore-missing-imports

# Unit tests — must pass without any external services
python -m pytest tests/surface/ tests/research/ -q
```

All three commands must exit cleanly before you open a PR.

### 4. (Optional) Start a local database for integration tests

```bash
# Start a fresh PostgreSQL instance via compose.dev.yaml
podman-compose -f compose.dev.yaml up -d

# Point the test suite at it
export TEST_DATABASE_URL=postgresql+asyncpg://orbtest:orbtest-only@127.0.0.1:15432/orb_test

# Now integration tests will run instead of being skipped
python -m pytest tests/surface/test_orb_e2e.py -v
```

The `compose.dev.yaml` database is disposable. The conftest fixture creates an isolated `alt_test_<uuid>` database per test run and drops it on teardown — your dev database is never modified.

---

## Running tests

### Unit tests (no external services required)

```bash
python -m pytest -q \
  --ignore=tests/test_process_breakout_integration.py \
  --ignore=tests/test_intelligence_export_integration.py \
  -k "not (worker_and_exporter or content_digest_covers or attribution_readable)"
```

Expected: **~900 tests, <15 seconds**. These run on every machine without any setup.

### Integration tests (require PostgreSQL)

```bash
export TEST_DATABASE_URL=postgresql+asyncpg://ci:ci@localhost:5432/backend_test
python -m pytest tests/surface/test_orb_e2e.py -v
```

The seven-step E2E test (`test_step1_or_finalization` through `test_step7_db_ledger_consistency`) covers the full OR collection → breakout → fill → stop → EOD → reconcile lifecycle. See [`docs/testing-guide.md`](docs/testing-guide.md) for a detailed explanation.

### Reproduce CI locally

```bash
python -m ruff check app/
python -m mypy app/orb_*.py --ignore-missing-imports
python -m pytest -q \
  --ignore=tests/test_process_breakout_integration.py \
  --ignore=tests/test_intelligence_export_integration.py \
  -k "not (worker_and_exporter or content_digest_covers or attribution_readable)" \
  --cov=app --cov-fail-under=60
```

### Fast feedback during development

```bash
# Stop on first failure, short tracebacks
python -m pytest tests/surface/ -x -q --tb=short
```

---

## Code standards

### Session parameter pattern

Every function in the ORB trading path must accept an explicit session parameter:

```python
# ✅ Correct
async def my_function(
    executor: Executor,
    session: ORBSessionState | None = None,
) -> None:
    sess = session if session is not None else _sess()
    ...

# ❌ Wrong — not unit-testable, fails after session teardown
async def my_function(executor: Executor) -> None:
    sess = _sess()
    ...
```

This pattern makes functions unit-testable without global state and prevents `AssertionError` in background tasks that outlive a session.

### Type checking

All files under `app/orb_*.py` are covered by mypy strict mode. Run:

```bash
python -m mypy app/orb_*.py --ignore-missing-imports
```

This must produce **zero errors** before merging.

### Linting

Ruff enforces E, F, I (import sort), and UP (pyupgrade) rules. Line length is 100. SQL-heavy modules get an E501 exception (see `pyproject.toml`). Run:

```bash
python -m ruff check app/
# Auto-fix safe issues:
python -m ruff check --fix app/
```

### Tests for new code

Every new function in the trading path (`app/orb_*.py`) needs at least one unit test in `tests/surface/`. Use `AsyncMock` for the executor, `_TestSessionFactory` for the DB session, and `patch("app.orb_worker._session", mock_session)` for the global session. See [`docs/testing-guide.md`](docs/testing-guide.md) for templates.

### Commit message style

```
type(scope): short imperative summary

Longer explanation of *why* (not what — the diff shows what).
Reference the trading rule, paper citation, or bug scenario.

Co-Authored-By: ...  (if applicable)
```

Types: `feat`, `fix`, `refactor`, `test`, `docs`, `ci`, `chore`.

---

## Adding a database migration

The DB schema is managed by Alembic. Every migration that adds tables used by `alt_paper_executor` or `alt_paper_reader` must also grant the appropriate privileges.

```bash
# 1. Generate a new revision
alembic revision --autogenerate -m "short_description"

# 2. Review the generated file in migrations/versions/
#    Add grants at the end of the upgrade() function:
#
#    op.execute("GRANT INSERT, SELECT ON orb_new_table TO alt_paper_executor")
#    op.execute("GRANT SELECT ON orb_new_table TO alt_paper_reader")

# 3. Run migrations locally to verify
alembic upgrade head

# 4. Update the expected schema version in two places:
#    - ops/portable/setup_db.py  (line: if ver != "NNNN_description":)
#    - kube/apply.sh             (line: [[ "$MIG" == "NNNN_description" ]])
```

The setup_db.py check is a correctness guard — it ensures the image and the database agree on the expected final migration. If you skip updating it, the deployment init container will exit with `UNEXPECTED_SCHEMA`.

---

## Pull request requirements

Before requesting review:

- [ ] `python -m ruff check app/` — zero errors
- [ ] `python -m mypy app/orb_*.py --ignore-missing-imports` — zero errors
- [ ] `python -m pytest -q ...` (unit suite) — all pass
- [ ] If DB schema changed: `setup_db.py` and `kube/apply.sh` updated
- [ ] If trading-path function added: at least one unit test in `tests/surface/`
- [ ] If `inspect.getsource()` tests exist for refactored code: check that they inspect the helper as well (see [`docs/testing-guide.md`](docs/testing-guide.md#source-inspection-tests))
- [ ] CI green on the PR branch (Migrated backend tests ✅ + Build and publish reader image ✅)

### What reviewers check

1. Session param pattern followed for all new ORB functions
2. No `_sess()` calls in function bodies (use `sess` local)
3. No hardcoded schema version strings left stale
4. Test covers the actual failure scenario, not just the happy path
5. No secrets, credentials, or account identifiers in code or tests

---

## Triggering a paper image build

The paper image (`ghcr.io/rrbanda/alt-backend-paper`) is built by the `paper-release-signer` workflow, which runs the full test suite inside an ARM64 container before pushing the multi-arch image with provenance attestation.

```bash
# Option A: file-based trigger (automated release pipeline)
date > .github/paper-release-request
git add .github/paper-release-request
git commit -m "ci: request paper release"
git push

# Option B: manual trigger via GitHub CLI
gh workflow run "Isolated Paper release signer" --ref main
```

The reader image (`ghcr.io/rrbanda/alt-backend-reader`) is built automatically on every push to `main`.

After a new paper image is published, deploy it with:

```bash
bash kube/apply.sh   # auto-detects latest digest from GHCR
# or with explicit digest:
PAPER_IMAGE="ghcr.io/rrbanda/alt-backend-paper@sha256:<digest>" bash kube/apply.sh
```

---

## Repository layout

```
alt-backend/
├── app/
│   ├── orb_worker.py          Session orchestrator — runs the daily ORB session
│   ├── orb_session.py         Session persistence, universe orchestration, OR collection branch
│   ├── orb_scan.py            Pre-market scan candidates, catalyst-first ranking, ETF floor
│   ├── orb_or_collection.py   OR data collection, candidate ranking, intel tiers
│   ├── orb_entry.py           Breakout handler, process_breakout_signal, cancel-if-unfilled
│   ├── orb_signal.py          Signal validation — preconditions, pricing, quote classification
│   ├── orb_persist_entry.py   Entry DB writes — signals, positions, attributions
│   ├── orb_monitor.py         Reconciliation, periodic polling, EOD exit
│   ├── orb_stops.py           Stop/target submission, emergency close, breakeven
│   ├── orb_fills.py           Fill events, position close, residual cancellation
│   ├── orb_eod.py             EOD phase, liquidation
│   ├── orb_restore.py         F9 restart — restores session state from DB
│   ├── orb_cleanup.py         Prior-session residual close (runs at session start)
│   ├── orb_universe.py        ADV universe, sector SMA filter, OR baseline
│   ├── orb_utilities.py       Shared helpers (ET timezone, sleep, authorization)
│   ├── execution/             Broker-agnostic execution layer
│   │   ├── base.py            Executor protocol (interface)
│   │   ├── intents.py         BuyIntent, StopIntent, ExitIntent, ORBSessionState
│   │   ├── alpaca.py          AlpacaExecutor — all broker HTTP calls live here
│   │   └── simulated.py       SimulatedExecutor — deterministic test execution
│   ├── research/
│   │   ├── alt_orb.py         ATR, RVOL, signal math — pure functions
│   │   └── orb_portfolio.py   Position sizing — 6-constraint allocator
│   └── routers/
│       ├── live.py            Dashboard API (positions, account, worker-status, SSE)
│       └── intelligence_export.py  Read-only export for alt-agi
├── migrations/                Alembic migration scripts (0001 → 0074)
├── tests/
│   ├── conftest.py            DB fixture (creates temp DB, runs migrations, tears down)
│   ├── surface/               Unit tests — no DB or Alpaca required
│   └── research/              Strategy math tests
├── kube/
│   ├── apply.sh               Canonical deploy script — pulls GHCR, starts all pods
│   └── *.yaml                 Kubernetes-compatible pod manifests
├── ops/
│   ├── DEPLOYMENT.md          Authoritative deployment reference
│   └── portable/setup_db.py  Init container — migrations + DB role creation
├── docs/
│   ├── adr/                   Architecture decision records
│   ├── module-map.md          15-module ORB architecture diagram
│   ├── architecture.md        Session lifecycle and data model
│   ├── testing-guide.md       Test patterns and integration test setup
│   └── runbook.md             Day-to-day operational procedures
├── .github/workflows/
│   ├── backend-tests.yml      Unit tests + container verification (every push)
│   ├── build-reader.yml       Reader image build (push to main)
│   ├── paper-release-signer.yml  Signed paper image (triggered manually)
│   └── request-paper-release.yml  File-based trigger for paper release
├── compose.paper.yaml         Production trading stack
├── compose.dev.yaml           Local development (disposable postgres)
├── compose.reader.yaml        Intelligence reader sidecar
├── Containerfile.paper        Multi-role paper image definition
├── Dockerfile.reader          Reader image definition
└── pyproject.toml             Build, lint, mypy, test, coverage configuration
```

For a detailed explanation of the 15-module ORB architecture and the dependency hierarchy between modules, see [`docs/module-map.md`](docs/module-map.md).
