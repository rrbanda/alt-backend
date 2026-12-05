# Altoguarda — Autonomous Paper Trading Backend

Autonomous algorithmic trading backend implementing the **ALT-ORB-01** opening range breakout strategy on the Alpaca Paper (simulated) account. Runs every US market day without human intervention.

> **Live execution is permanently disabled.** `ALTOGUARDA_LIVE_EXECUTION_ENABLED=true` raises `ValueError` at config load. No real-money orders are possible.

---

## What it does

Every trading day:

1. **~8:30 AM ET** — Fetches pre-market scan candidates from alt-agi; builds universe of 30 US equities by ADV + catalyst score. SPY and QQQ added as ETF floor.
2. **9:30–9:35 ET** — Observes the five-minute opening range via IEX WebSocket for each symbol
3. **9:35 ET** — Computes RVOL, ranks top 20, freezes candidates, fetches intelligence tiers from alt-agi
4. **Entry window** — Monitors all 20 candidates for breakout signals; 60-second candle-close confirmation; submits bracket orders (entry + stop + target)
5. **Continuous** — Reconciles fills against broker state; places protective stops; manages breakeven moves; runs periodic REST fallback polling
6. **Close − 15 min** — Cancels open entries, cancels stops, submits market exits for all protected positions
7. **Post-close** — Records realized P&L, signals, and attribution; persists session stats

Handles partial fills, cancellation races, lost-ack recovery, and container crash/restart (F9 recovery from DB) automatically.

---

## Strategy — ALT-ORB-01

**Type:** Intraday opening range breakout · Long-only · US equities

| Parameter | Value |
|-----------|-------|
| Opening range | 09:30–09:35 ET (5 minutes) |
| Universe | Pre-market catalyst scan (up to 30) + SPY/QQQ floor |
| Candidate selection | Top 20 by RVOL ≥ 1.0 at 9:35 freeze |
| Entry trigger | First trade crossing above OR high, bullish candle |
| Entry price | Limit at OR high + 0.025 × ATR14; retest entry if ask > limit |
| Stop distance | 0.10 × ATR14 from actual fill |
| Profit target | 2R (2× risk) as bracket target leg |
| EOD liquidation | 15 minutes before scheduled close |
| Risk per trade | 0.25% of account equity |
| Portfolio risk cap | 2.0% of account equity |
| Data feed | IEX (paper accounts) |

Adapted from: Zarattini, Barbon and Aziz, *A Profitable Day Trading Strategy for the U.S. Equity Market*, Swiss Finance Institute Research Paper 24-98.

---

## Code architecture

Strategy is separated from execution. `AlpacaExecutor` is the only file that imports the Alpaca SDK — `orb_worker.py` and all strategy modules are broker-agnostic.

```
app/research/alt_orb.py         pure signal math (ATR14, RVOL, breakout)
app/research/orb_portfolio.py   pure position sizing (6 capital constraints)
app/execution/intents.py        BuyIntent, StopIntent, ExitIntent dataclasses
app/execution/base.py           Executor protocol (broker interface)
app/execution/alpaca.py         AlpacaExecutor — ALL Alpaca HTTP calls, only here
app/execution/simulated.py      SimulatedExecutor — deterministic, for testing
```

**ORB trading path — 15 focused modules** (split from a 3,900-line monolith):

| Module | Responsibility |
|--------|---------------|
| `orb_worker.py` | Session orchestrator — `run_session()`, `main()` |
| `orb_session.py` | Session persistence, universe orchestration, OR collection |
| `orb_scan.py` | Pre-market scan, catalyst ranking, ETF floor |
| `orb_or_collection.py` | OR data, candidate freeze, intel tiers |
| `orb_universe.py` | ADV universe, sector SMA filter, OR baseline |
| `orb_entry.py` | Breakout handler, `process_breakout_signal` |
| `orb_signal.py` | Signal validation, bracket pricing, preconditions |
| `orb_persist_entry.py` | Entry DB writes, attribution, bracket records |
| `orb_stops.py` | Stop/target submission, emergency close, breakeven |
| `orb_fills.py` | Fill event handling, position close |
| `orb_monitor.py` | `reconcile_position`, periodic polling, EOD exit |
| `orb_eod.py` | EOD phase, `eod_liquidation` |
| `orb_restore.py` | F9 restart — restore session from DB |
| `orb_cleanup.py` | Prior-session residuals, orphan close |
| `orb_utilities.py` | Shared helpers (ET timezone, `_wait_until`) |

See [`docs/module-map.md`](docs/module-map.md) for the full import DAG and routing tables.  
See [`diagrams/orb-module-dependencies.png`](diagrams/orb-module-dependencies.png) for the visual.

---

## Container architecture

Three images; five pods:

```
ghcr.io/rrbanda/alt-backend-paper    →  api + orb-worker + setup-db (init)
ghcr.io/rrbanda/alt-backend-reader   →  alt-backend-reader (intelligence export)
ghcr.io/rrbanda/alt-agi              →  alt-agi (intelligence pipeline)
```

Deployed as Kubernetes-compatible pods via `podman kube play`:

```
altoguarda-paper network (internal)
  ├── db               PostgreSQL 16 — authoritative ledger
  ├── api              FastAPI REST, port 18849 (127.0.0.1 only)
  └── orb-worker       ALT-ORB-01 executor (no external port)

intelligence-bridge network
  ├── alt-agi          Intelligence pipeline, port 8090
  └── alt-backend-reader  Export API, port 18851

Persistent volumes (exactly 2):
  altoguarda-paper-data  — PostgreSQL data directory
  alt-agi-data           — ALT-AGI DuckDB database
```

See [`diagrams/orb-container-architecture.png`](diagrams/orb-container-architecture.png).

---

## Deployment

**Canonical method:** `bash kube/apply.sh`

The script auto-detects the latest signed paper image from GHCR, creates all networks, applies secrets, starts all 5 pods in dependency order, and verifies health.

### Prerequisites (one-time)

```bash
# 1. Register podman secrets (broker keys, DB passwords)
#    See ops/DEPLOYMENT.md — Prerequisites for the full list of required secrets

# 2. Create networks (apply.sh also creates these if missing)
podman network create altoguarda-paper
podman network create intelligence-bridge
```

### Deploy

```bash
# Auto-detect latest paper image and deploy everything
bash kube/apply.sh

# Or pin to a specific digest
PAPER_IMAGE="ghcr.io/rrbanda/alt-backend-paper@sha256:<digest>" bash kube/apply.sh

# Tear down (data volumes preserved)
bash kube/apply.sh --down
```

### Verify

```bash
# All 5 pods running
podman pod ls

# Worker connected to Alpaca
podman logs orb-worker-orb-worker 2>&1 | grep "alpaca_connected"

# API health
curl -s http://127.0.0.1:18849/api/v1/health

# DB schema current
podman exec -e PGPASSWORD=<db_admin_password> db-db \
  psql -U postgres -d observer -XAt -c "SELECT version_num FROM alembic_version"
# Expected: 0074_orb_data_retention
```

For the complete deployment reference see [`ops/DEPLOYMENT.md`](ops/DEPLOYMENT.md).  
For first-time runner setup see [`docs/deploy-runner-setup.md`](docs/deploy-runner-setup.md).

---

## Automated deploy via GitHub Actions

A self-hosted macOS runner can deploy automatically after every paper image build:

1. Register a runner: `kube/README.md` → Quick start
2. After CI builds the paper image → `deploy-local.yml` triggers on the Mac
3. After deploy succeeds → `functional-tests.yml` runs 8 curl-based API tests and posts a report to the GitHub Actions job summary

```
push → CI tests → paper image build → deploy to Mac → functional tests
```

---

## Development

```bash
# 1. Install
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev,research]"

# 2. Run unit tests (no DB or Alpaca needed, ~15s)
python -m pytest -q \
  --ignore=tests/test_process_breakout_integration.py \
  --ignore=tests/test_intelligence_export_integration.py \
  -k "not (worker_and_exporter or content_digest_covers or attribution_readable)"

# 3. Type check (all 15 ORB modules)
python -m mypy app/orb_*.py --ignore-missing-imports

# 4. Lint
python -m ruff check app/

# 5. Integration tests (need PostgreSQL)
TEST_DATABASE_URL=postgresql+asyncpg://ci:ci@127.0.0.1:5432/backend_test \
  python -m pytest tests/surface/test_orb_e2e.py -v
```

See [`CONTRIBUTING.md`](CONTRIBUTING.md) for the full contributor guide including migration steps, session param pattern, and PR checklist.

---

## CI/CD

| Workflow | Trigger | Runs on | Output |
|----------|---------|---------|--------|
| `backend-tests.yml` | Every push/PR | ubuntu-latest | ruff + mypy (15 ORB modules) + 896 unit tests + coverage |
| `build-reader.yml` | Push to `main` | ubuntu-latest | Builds + pushes `alt-backend-reader` to GHCR |
| `paper-release-signer.yml` | File change or `workflow_dispatch` | arm64 runner | ARM64-tested + multi-arch paper image, pushed to GHCR |
| `request-paper-release.yml` | Push to `.github/paper-release-request` | — | Calls the signer automatically |
| `deploy-local.yml` | After paper image build, or manually | **self-hosted Mac** | Pulls GHCR images → `kube/apply.sh` → health check |
| `functional-tests.yml` | After deploy succeeds | **self-hosted Mac** | 8 curl-based API test groups → markdown summary |

**Publish a new paper image:**
```bash
date > .github/paper-release-request && git add . && git commit -m "ci: request paper release" && git push
```

---

## Intelligence integration with alt-agi

alt-agi acts as a **candidate gate** — it determines which of the 20 RVOL-ranked candidates are eligible for breakout monitoring. It does not modify position sizing, entry timing, stop levels, or strategy mechanics.

| Mode | Behavior |
|------|---------|
| `disabled` | No intelligence fetched. All 20 candidates proceed. |
| `shadow` | Tiers fetched and recorded. All 20 watched. No trade affected. |
| `active_paper` | Doubtful-tier candidates excluded from breakout watchlist. |

Intelligence failure defaults to all 20 candidates proceeding (fail-open). The gate threshold (`ALT_AGI_GATE_THRESHOLD: 0.50`) sets the fraction of ranked candidates approved.

For the complete integration design see [`docs/architecture.md`](docs/architecture.md).

---

## Documentation

| Document | Contents |
|----------|---------|
| [`CLAUDE.md`](CLAUDE.md) | AI coding agent orientation — invariants, patterns, routing |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | Dev setup, test tiers, migration steps, PR checklist |
| [`docs/module-map.md`](docs/module-map.md) | 15-module routing tables, import DAG, session phase map |
| [`docs/architecture.md`](docs/architecture.md) | Session lifecycle, concurrency model, state machines |
| [`docs/data-model.md`](docs/data-model.md) | 10 DB tables, FK ordering, ORBPositionState machine |
| [`docs/runbook.md`](docs/runbook.md) | On-call reference — failure scenarios, SQL queries |
| [`docs/testing-guide.md`](docs/testing-guide.md) | Two-tier tests, mock patterns, 7-step E2E map |
| [`docs/GLOSSARY.md`](docs/GLOSSARY.md) | 29 trading and system domain terms |
| [`ops/DEPLOYMENT.md`](ops/DEPLOYMENT.md) | Authoritative deployment reference |
| [`docs/deploy-runner-setup.md`](docs/deploy-runner-setup.md) | Self-hosted runner setup for GitHub Actions deploy |
| [`diagrams/`](diagrams/) | Architecture diagrams (SVG + PNG + editable .excalidraw) |

---

## Safety guarantees

- **Live execution blocked in code.** `ALTOGUARDA_LIVE_EXECUTION_ENABLED=true` raises `ValueError` at config load — cannot be enabled at runtime.
- **Account identity verified on startup.** The worker aborts if the Alpaca account ID does not match `ALTOGUARDA_PAPER_ACCOUNT_ID`.
- **No unrelated position modifications.** Symbols held by other strategies are detected and excluded from ORB entry eligibility.
- **Deterministic client order IDs.** Every broker submission uses a deterministic `client_order_id` derived from session and symbol, enabling recovery of accepted orders after a lost network response without duplicate submission.
- **P&L double-count prevented.** `was_first_close` boolean from `_process_position_close` gates P&L accumulation against concurrent `reconcile_position` calls (asyncio cooperative atomicity guarantee).
- **Bracket stop activation handled.** Alpaca bracket stop legs start in `"held"` status before the entry fills. The reconciliation layer recognises `"held"`, `"pending_replace"`, and `"accepted_for_bidding"` as active-stop states to prevent premature stop re-placement (the 403 storm).
