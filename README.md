# alt-backend

**Active investing, made deliberate.** alt-backend is the API server for a personal trading platform that connects your household's investment accounts, identifies post-earnings momentum opportunities, sizes them against your actual risk budget, and walks you through every step from signal to placed order — with a full audit trail.

**ALT-MOM-01 is the only selectable trading strategy.** Selecting it schedules a momentum scan. Alpaca Paper execution requires separate owner authorization under the [Paper runbook](docs/headless-standing.md). The one-share AAPL check validates broker execution; it is not another strategy. PEAD, SEC EPS and opening-range breakout references below are for historical research.

---

## Table of contents

1. [Features](#features)
2. [Tech stack](#tech-stack)
3. [Project structure](#project-structure)
4. [Quick start](#quick-start)
5. [Configuration](#configuration)
6. [Authentication](#authentication)
7. [API overview](#api-overview)
8. [Database migrations](#database-migrations)
9. [Running tests](#running-tests)
10. [Research backtest pipeline](#research-backtest-pipeline)
11. [Implementation status](#implementation-status)
12. [Evidence gates](#evidence-gates)

---

## Features

**Portfolio view across all your accounts**
Import holdings from taxable, IRA, Roth, and 401(k) accounts. The platform reconciles your full household picture — equity, bonds, cash — against a target allocation you confirm, not one it infers.

**Household rebalancing planner**
When your allocation drifts beyond the threshold you set, the planner produces a deterministic exchange plan using only available IRA cash. It never touches taxable accounts unless you explicitly permit it, and it never creates a 401(k) order.

**Employer plan paycheck tracking**
Import paycheck contribution lines from your 401(k) provider and verify that employee and employer contributions matched your election, fund by fund. Discrepancies are flagged and held for review.

**PEAD signal discovery**
The platform screens for Post-Earnings Announcement Drift: stocks where earnings came in above expectations and price action confirmed the signal over three sessions. Each candidate is sized against your actual funded equity and sector exposure before it becomes a trade proposal.

**Risk-aware position sizing**
Every proposed size is derived from your real account balances, risk fraction, sector cap, and existing reservations. Two concurrent requests for the same capacity resolve to exactly one winner. The platform shows the binding constraint — not a rounded guess.

**Trade ticket lifecycle**
A signal becomes a ticket. You claim it manually or authorize the gateway. Manual instructions never create a broker order. Gateway authorization requires your enrolled signing key, checks mode and identity, and commits an audit event before any broker call. Lost acknowledgments are recovered by querying the broker directly — never by resubmitting.

**Alpaca paper integration**
Connect your Alpaca paper account to read positions, orders, and fills. Strategy-driven submission requires a qualified stop-only order form with independently verified protection after partial fills. Paper submission is currently blocked.

**Immutable audit chain**
Every material action — authorization, dispatch, fill, clearance — is appended to an RFC 8785 hash chain. The chain can be verified independently. No row is ever updated or deleted by the application.

**Grounded chat**
Ask questions about your open tickets and signals. The assistant cites only stored, verified decision records — it cannot change a size, override a risk limit, or grant authority.

---

## Tech stack

| Layer | Technology |
|---|---|
| Runtime | Python 3.12 |
| Web framework | FastAPI 0.115+ with Uvicorn |
| Database | PostgreSQL 16, SQLAlchemy 2 async, Alembic |
| Cache | Redis 7 |
| Validation | Pydantic V2, pydantic-settings |
| Auth | HS256 JWT (desk assertion), API key (`secrets.compare_digest`) |
| Cryptography | Ed25519 via pyca/cryptography, RFC 8785 audit chain |
| Research sim | NautilusTrader (optional `research` extra) |
| Broker (paper) | alpaca-py 0.45, scoped read adapter |
| Containerisation | Docker, Docker Compose |

---

## Project structure

```
alt-backend/
├── app/
│   ├── main.py              # FastAPI app factory and lifespan
│   ├── config.py            # pydantic-settings — all env vars
│   ├── auth.py              # require_auth (JWT) + require_publisher (API key)
│   ├── database.py          # async SQLAlchemy engine + get_db dependency
│   ├── brokers/
│   │   ├── port.py          # BrokerPort protocol (LimitWithStop)
│   │   ├── fake.py          # FakeBroker — offline test adapter
│   │   ├── alpaca_paper.py  # Alpaca paper observations and order lookup
│   │   └── alpaca_order_terms.py  # Order-term vetoes and E04 gate
│   ├── models/              # 22 SQLAlchemy ORM models (numeric(38,18) for money)
│   ├── schemas/             # 13 Pydantic V2 schema files
│   ├── routers/             # 18 FastAPI routers (all /api/v1 prefix, auth gated)
│   ├── services/            # 23 service modules (business logic, no broker calls)
│   └── research/            # Pure-function research modules (no DB at import)
│       ├── decisions.py     # Frozen PEAD/household evaluation policies
│       ├── pead.py          # SUE, net return, entry gap functions
│       ├── nautilus_replay.py  # NautilusTrader single-event backtest runner
│       ├── sec_yoy.py       # STRAT-002 SEC EPS YOY signal
│       ├── sec_study.py     # STRAT-002 forward event study report
│       ├── sec_universe.py  # SEC EDGAR 10-Q universe fetcher
│       ├── dataset_assembler.py  # Content-addressed dataset builder
│       ├── register_study.py    # Pre-registration enforcement
│       └── trial_worker.py  # Study window processor (NautilusTrader)
├── migrations/
│   └── versions/            # 10 Alembic migrations (0001–0010)
├── scripts/
│   ├── prepare_backtest.py  # Step 1: assemble study window datasets
│   ├── register_backtest.py # Step 2: pre-register windows in DB
│   └── run_backtest.py      # Step 3: queue, run and report a trial
├── tests/                   # Pytest suites, including disposable-DB integration tests
├── contracts/openapi.yaml   # Versioned OpenAPI 3.1 contract
├── Dockerfile
├── docker-compose.yml
└── .env.example
```

---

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

## Configuration

Copy `.env.example` to `.env`. Required values before authenticated routes work:

| Variable | Purpose |
|---|---|
| `POSTGRES_PASSWORD` | Database password |
| `INSTALLATION_ID` | Unique deployment identifier (any non-empty string) |
| `OWNER_SUBJECT` | JWT `sub` claim for the enrolled owner |
| `DESK_ASSERTION_SECRET` | HS256 signing key for desk Bearer tokens |
| `ENVIRONMENT` | `paper` (default), `live`, or `test` |
| `TRADING_MODE` | `PAPER` (default) or `LIVE` |

Optional for Alpaca paper reads:

| Variable | Purpose |
|---|---|
| `ALPACA_KEY_ID` | Alpaca paper API key |
| `ALPACA_SECRET_KEY` | Alpaca paper API secret |
| `ALPACA_EXPECTED_ACCOUNT_NUMBER` | Expected paper account number (identity check) |

Optional for research:

| Variable | Purpose |
|---|---|
| `PEAD_RESEARCH_ARCHIVE` | Path to content-addressed dataset files |
| `PEAD_SCAN_ARCHIVE` | Path to daily PEAD scan JSON files |
| `SEC_YOY_ARCHIVE` | Path to SEC EPS YOY export files |

`DATABASE_URL`, when set, overrides all `POSTGRES_*` variables for the API, worker, and Alembic.

---

## Authentication

All routes under `/api/v1` require a Bearer token except `GET /api/v1/capabilities`.
`GET /health` is public with no side effects.

### Generating a desk assertion (owner)

```bash
python - <<'EOF'
import time, json
from jose import jwt

payload = {
    "sub": "your-OWNER_SUBJECT",
    "iss": "alpharadar-desk",        # matches DESK_ISSUER
    "aud": "alt-backend",            # matches DESK_AUDIENCE
    "scope": "paper:your-INSTALLATION_ID",   # ENVIRONMENT:INSTALLATION_ID
    "mode": "PAPER",                 # matches TRADING_MODE
    "iat": int(time.time()),
    "exp": int(time.time()) + 290,   # max 300 seconds
}
token = jwt.encode(payload, "your-DESK_ASSERTION_SECRET", algorithm="HS256")
print(token)
EOF
```

```bash
# Use the token
curl -H "Authorization: Bearer <token>" http://localhost:8000/api/v1/accounts
```

### Publisher key (briefings only)

```bash
curl -H "X-API-Key: your-AGENT_API_KEY" \
     -X POST http://localhost:8000/api/v1/briefings \
     -d '{"title":"...", "body":"..."}'
```

---

## API overview

Start with [How to connect a UI server to the backend](docs/api-first-client.md) for deployed routes, authentication and a positions example. The versioned contract is [`contracts/openapi.yaml`](contracts/openapi.yaml).

| Group | Paths | Notes |
|---|---|---|
| Trading | `/trading/watchlist`, `/trading/scans`, `/trading/watchlist/{id}/evidence`, `/trading/watchlist/{id}/tickets` | PEAD signal discovery |
| Tickets | `/tickets`, `/tickets/{id}` + 6 mutations | Manual claim, authorize, decline, receipt |
| Orders / Positions | `/orders`, `/orders/{id}`, `/positions`, `/positions/{id}/exit-reviews` | Read-only observations |
| Household | `/household`, `/household/mandate`, `/household/plans` + 5 sub-routes | Rebalancing planner |
| Employer plans | `/employer-plans/{id}/imports`, `/plan-imports/{id}/confirm`, + 6 more | 401(k) paycheck import |
| Accounts | `/accounts` + 6 sub-routes | Enroll, sync, disconnect, evidence |
| Strategies / Research | `/strategies`, `/backtests`, `/research-reports` | ALT-MOM-01 discovery; historical research reports |
| Risk / Controls | `/risk`, `/risk/history`, `/risk/what-if`, `/controls`, `/controls/freeze`, `/controls/reopen` | Sizing, gate, kill switch |
| Market data | `/market/clock`, `/market/quotes`, `/market/bars`, `/market/regime` + 3 more | Alpaca IEX (read-only) |
| Alerts / Briefings | `/alerts`, `/briefings`, `/notification-preferences` | Publisher-keyed write |
| Chat | `/threads`, `/threads/{id}/messages` | Grounded, decision-scoped |
| Home / Activity | `/home`, `/activity`, `/session`, `/capabilities`, `/events/stream` | SSE stream |
| Audit | `/audit/events`, `/audit/verification` | RFC 8785 chain |
| Operations | `/diagnostics`, `/reconciliations`, `/settlements` | Ops-only |

---

## Database migrations

```bash
# Apply all pending migrations
alembic upgrade head

# Roll back one step
alembic downgrade -1

# Generate a new migration after model changes
alembic revision --autogenerate -m "describe_change"
```

10 migrations are applied in order:

| Migration | Contents |
|---|---|
| 0001 | Platform bootstrap: gate (scoped), job lease (fenced), audit chain |
| 0002 | All WP02–WP08 tables: accounts, holdings, mandate, employer plans, paycheck, rebalance, strategy, signal, risk, ticket, order WAL, alert, briefing, chat, activity, reconciliation, settlement |
| 0003 | Ticket claim bindings (immutable channel record) |
| 0004 | Payroll evidence revisions (source-specific batch identity) |
| 0005 | Desk command idempotency log |
| 0006 | Decision replay records |
| 0007 | Grounded chat thread context |
| 0008 | Session scan results |
| 0009 | Registered study windows |
| 0010 | Funded capacity reservations |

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

## Research backtest pipeline

Three-step process for running a broad-universe STRAT-002 (SEC EPS YOY) backtest.
Pilot accessions (four-issuer study) are automatically excluded.

### Step 1 — Assemble datasets (run before looking at results)

```bash
export ALPACA_KEY_ID=...
export ALPACA_SECRET_KEY=...

python scripts/prepare_backtest.py \
  --archive  /path/to/research_archive \
  --dev-start     2020-01-01 --dev-end     2022-12-31 \
  --wf-start      2023-01-01 --wf-end      2023-12-31 \
  --holdout-start 2024-01-01 --holdout-end 2024-12-31 \
  --cik-map  /path/to/sp500_ciks.json \
  --out      study_manifest.json
```

Fetches 10-Q filings from SEC EDGAR (free, rate-limited) and Alpaca IEX daily prices.
Each window is saved as a content-addressed `<sha256>.json` file.

### Step 2 — Pre-register windows (commits before seeing results)

```bash
unset ALPACA_KEY_ID ALPACA_SECRET_KEY   # research worker must run without broker creds

python scripts/register_backtest.py \
  --manifest  study_manifest.json \
  --source-ref "SEC_EDGAR:10-Q:sp500-universe-2020-2024"
```

Locks dataset digests, window dates and policy in the database atomically.
Prevents holdout contamination. Requires the prior window to be COMPLETE before the next.

### Step 3 — Run a trial

```bash
python scripts/run_backtest.py --manifest study_manifest.json --window DEVELOPMENT
# If gate passes (positive mean excess return over SPY):
python scripts/run_backtest.py --manifest study_manifest.json --window WALK_FORWARD
python scripts/run_backtest.py --manifest study_manifest.json --window LOCKED_HOLDOUT
```

Gates:
- **STRAT-002**: positive mean excess price return over SPY across all matched events
- **STRAT-001-PEAD** (NautilusTrader sim): ≥100 closed trades required to report P&L — needs analyst consensus data (paid provider) for a broad universe

---

## Implementation status

| Capability | Status |
|---|---|
| Platform bootstrap (gate, audit chain, job lease, liveness) | ✅ Complete |
| Auth (NextAuth JWT + API key) | ✅ Complete |
| All 95 API routes, auth-gated | ✅ Complete |
| Investment book, employer plans, paycheck verification | ✅ Complete |
| Household planner (H1 oracle exact) | ✅ Complete |
| Risk sizing (T1=49, T2=20, concurrent reservation) | ✅ Complete |
| PEAD pure functions (S1 SUE, S4 net R) | ✅ Complete |
| Ticket lifecycle (fake adapter, BT1/X5 crash recovery) | ✅ Complete |
| Alpaca paper broker (read: positions, orders, fills) | ✅ Complete |
| STRAT-002 SEC EPS YOY event study | ✅ Complete |
| STRAT-001 PEAD NautilusTrader replay (single-event) | ✅ Complete |
| Broad-universe backtest pipeline (scripts) | ✅ Complete |
| Paper order submission (stop-only: DAY entry + GTC stop) | Blocked: exact form and partial-fill coverage unqualified |
| STRAT-001 broad-universe costed sim | 🔒 Needs analyst consensus data |
| Live trading (IBKR) | 🔒 Gated by Q1, E05, E06 |

---

## Evidence gates

Outstanding evidence required before capabilities can be promoted:

| ID | Blocks | Description |
|---|---|---|
| E01 | Claiming endpoints are production-ready | Clean build, lock, migration, file-map recorded by owner |
| E02 | `PAPER_ELIGIBLE` for STRAT-001 | Validated historical and forward PEAD signals |
| E03 | Actionable PEAD tickets | Follows E02 |
| E04 | Paper order submission | Qualify exact signed parent/stop terms, observe partials, overnight protection, restart and independent reconciliation. A bracket with an additional profit target does not satisfy the strategy. |
| E05 | Live broker connection | Connected IBKR action observed |
| E06 | Gateway signer acceptance | Ed25519 signer and gateway acceptance |
| E07 | Production account / paycheck workflow | Real statement support verified |
| E08 | Production readiness | Deployed recovery drill |
| E09 | External launch | Jurisdiction, buyer, authority reviewed |

Deferred policy decisions (live trading authority, strategy freeze, preset allocation weights) also gate specific capabilities.
