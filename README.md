# Altoguarda — Autonomous Paper Trading Backend

Altoguarda is a production-grade autonomous algorithmic trading backend for simulated Paper execution on the Alpaca brokerage platform. It implements the **ALT-ORB-01** opening range breakout strategy and operates without any human intervention during market hours.

> **Live execution is permanently disabled.** This system executes only on the Alpaca Paper (simulated) account. No real-money orders are possible.

---

## What it does

Every trading day, the system:

1. **Pre-market** — Fetches real-time IEX market data, computes ATR(14) and 14-session opening volume baselines for the top 30 US equities by average daily dollar volume
2. **09:30–09:35 ET** — Observes the five-minute opening range for each eligible symbol using live IEX WebSocket trade data
3. **09:35 ET** — Computes Relative Volume (RVOL), ranks candidates, and freezes the top 20 as the day's opportunity set
4. **Entry window** — Monitors all 20 candidates continuously for breakout signals; sizes and submits bounded limit orders when qualifying crosses occur
5. **Throughout the session** — Places protective stop-market orders after confirmed fills, reconciles fills and cancellations, manages concurrent positions with mathematically enforced risk limits
6. **15 min before close** — Liquidates all remaining open positions and verifies the account is flat
7. **Post-close** — Records realized P&L, signals, and attribution data for performance analysis

The system handles partial fills, cancellation races, lost broker acknowledgments, and container restarts automatically — no operator action required.

---

## Strategy — ALT-ORB-01

**Type:** Intraday opening range breakout · Long-only · US equities

| Parameter | Value | Classification |
|-----------|-------|----------------|
| Opening range | 09:30–09:35 ET (5 minutes) | Published rule |
| Universe | Top 30 by ADV (IEX WebSocket limit) | Operational adaptation |
| Candidate selection | Top 20 by RVOL ≥ 1.0 | Published rule |
| Entry trigger | First trade crossing above OR high | Published rule |
| Entry direction | Bullish candle only (OR close > OR open) | Published rule |
| Entry price | Limit at OR high + 0.25 × (0.10 × ATR14) | Operational adaptation |
| Stop distance | 0.10 × ATR14 from actual fill price | Operational adaptation |
| Profit target | None — position held until stop or EOD | Published rule |
| EOD liquidation | 15 minutes before scheduled exchange close | Operational adaptation |
| Risk per trade | 0.25% of account equity | Operational adaptation |
| Portfolio risk cap | 2.0% of account equity | Operational adaptation |
| Symbol notional cap | 20% of account equity | Operational adaptation |
| Data feed | IEX (paper accounts; SIP requires live account) | Operational constraint |

Adapted from: Zarattini, Barbon and Aziz, *A Profitable Day Trading Strategy for the U.S. Equity Market*, Swiss Finance Institute Research Paper 24-98. ALT-ORB-01 excludes short positions, leverage, and borrowing from the published version.

---

## System components

**Code architecture — strategy separated from execution:**

```
app/research/alt_orb.py         pure signal functions (ATR, RVOL, breakout)
app/research/orb_portfolio.py   pure sizing math (6 constraints)
app/execution/intents.py        BuyIntent, StopIntent, ExitIntent (broker-agnostic)
app/execution/base.py           Executor protocol (interface)
app/execution/alpaca.py         AlpacaExecutor — ALL Alpaca HTTP calls, only here
app/execution/simulated.py      SimulatedExecutor — deterministic, for testing
app/orb_worker.py               session orchestrator — uses Executor, zero Alpaca knowledge
```

`orb_worker.py` generates order intents and manages DB state. `AlpacaExecutor` handles all
broker communication. Swap `AlpacaExecutor` for `SimulatedExecutor` to test the full session
against historical data without touching Alpaca.

**Container architecture — one image, multiple roles:**

```
┌─────────────────────────────────────────────────────────────────┐
│                   alt-backend-paper image                       │
│                                                                 │
│  ┌───────────┐  ┌─────────────┐  ┌──────────────────────────┐  │
│  │  api      │  │  orb-worker │  │  setup-db (exits)        │  │
│  │  port 8000│  │  ALT-ORB-01 │  │  alembic + DB roles      │  │
│  └─────┬─────┘  └──────┬──────┘  └──────────────────────────┘  │
│        │               │                      │                 │
└────────┼───────────────┼──────────────────────┼─────────────────┘
         │               │                      │
         └───────────────┴──────────────────────┘
                         │
              ┌──────────▼──────────┐
              │   PostgreSQL 16     │  ← authoritative ledger
              └─────────────────────┘
                                                 ┌──────────────────┐
                                                 │ alt-backend-reader│
                                                 │ Intelligence export│
                                                 │ API for alt-agi   │
                                                 └──────────────────┘
```

**Images published to GitHub Container Registry:**

| Image | Purpose |
|-------|---------|
| `ghcr.io/rrbanda/alt-backend-paper` | Multi-arch (arm64 + amd64). Runs api, orb-worker, setup-db roles |
| `ghcr.io/rrbanda/alt-backend-reader` | Read-only intelligence export API consumed by alt-agi |

---

## Deployment

### Prerequisites

- Podman and podman-compose installed
- Alpaca Paper account credentials (registered as podman secrets)
- One-time network setup

### Step 1 — Create the egress network

```bash
podman network create alpaca-egress
```

### Step 2 — Export credentials to a secrets directory

```bash
mkdir -p ~/.altoguarda/secrets && chmod 700 ~/.altoguarda/secrets
bash ops/scripts/export_secrets.sh ~/.altoguarda/secrets
```

This script reads from the existing registered podman secrets (`alpharadar-basic-observe-*`) and writes them as files that podman-compose can mount. Run once per machine.

### Step 3 — Start the trading stack

```bash
PAPER_IMAGE=ghcr.io/rrbanda/alt-backend-paper@sha256:<current-digest> \
SECRET_DIR=~/.altoguarda/secrets \
PAPER_EGRESS_NETWORK=alpaca-egress \
ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED=true \
ALTOGUARDA_PAPER_ACCOUNT_ID=<verified-paper-account-uuid> \
podman-compose -f compose.paper.yaml up -d
```

**What happens automatically on startup:**
- `setup-db` runs alembic migrations through `0067_intelligence_attribution`
- `setup-db` creates all application DB roles and applies table grants
- `setup-db` exits cleanly
- `api` and `orb-worker` start, connecting to the now-ready database
- `orb-worker` authenticates with Alpaca, fetches the exchange calendar, and either begins pre-market preparation or sleeps until the next eligible session

### Step 4 — Verify

```bash
# All services healthy
podman ps | grep altoguarda

# Worker connected and scheduled
podman logs altoguarda-paper_orb-worker_1 | tail -5

# API responding
podman exec altoguarda-paper_api_1 \
  python3 -c "import urllib.request,json; print(json.load(urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health')))"
```

**Expected output when market is closed:**
```
orb_worker_start version=ALT-ORB-01.1.0.0 feed_config=iex
GET https://paper-api.alpaca.markets/v2/calendar ... 200 OK
market_closed — sleeping Ns until pre-market
```

For the complete deployment reference including first-time DB commissioning and existing DB scenarios, see [`ops/DEPLOYMENT.md`](ops/DEPLOYMENT.md).

---

## Compose files

Three files, each with a single clear purpose:

| File | Use |
|------|-----|
| `compose.paper.yaml` | **Production** — full trading stack. Use this. |
| `compose.dev.yaml` | Local development — fresh postgres, no credentials needed |
| `compose.reader.yaml` | Intelligence reader sidecar — connects to same DB as trading stack |

---

## Configuration reference

### Required

| Variable | Description |
|----------|-------------|
| `PAPER_IMAGE` | Full image reference with digest: `ghcr.io/rrbanda/alt-backend-paper@sha256:...` |
| `SECRET_DIR` | Path to directory containing the 6 secret files |
| `PAPER_EGRESS_NETWORK` | Podman network with internet access for Alpaca endpoints |
| `ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED` | Must be exactly `true` to enable order submission |
| `ALTOGUARDA_PAPER_ACCOUNT_ID` | Verified Alpaca Paper account UUID |

### Optional — trading

| Variable | Default | Description |
|----------|---------|-------------|
| `ALTOGUARDA_PAPER_MARKET_DATA_FEED` | `iex` | Market data feed (`iex` or `auto`). SIP requires live-enabled account. |
| `ALTOGUARDA_PAPER_MAX_ALLOCATED_CAPITAL_USD` | `ACCOUNT_EQUITY` | Capital ceiling for position sizing |
| `API_PORT` | `18849` | Host port for the API service |

### Optional — intelligence integration (alt-agi)

| Variable | Default | Description |
|----------|---------|-------------|
| `ALT_AGI_API_URL` | `""` (disabled) | Base URL of the alt-agi intelligence service |
| `ALT_AGI_API_TOKEN` | `""` | Bearer token shared with alt-agi |
| `ALT_AGI_CONSUMER_MODE` | `disabled` | `disabled`, `shadow`, or `active_paper` |
| `ALT_AGI_REQUEST_TIMEOUT_SECONDS` | `5.0` | Timeout for intelligence API calls |
| `ALT_AGI_CACHE_MAX_SECONDS` | `300` | Intelligence cache TTL |

### Secrets (files in `$SECRET_DIR`)

| File | Contents |
|------|---------|
| `db_admin` | PostgreSQL superuser password |
| `executor_db` | `alt_paper_executor` role password |
| `read_db` | `alt_paper_reader` role password |
| `broker_key` | Alpaca API key ID |
| `broker_secret` | Alpaca API secret key |
| `broker_number` | Alpaca account number |

---

## Development

```bash
# 1. Start local database
podman-compose -f compose.dev.yaml up -d

# 2. Install with dev extras
pip install -e ".[dev,research]"

# 3. Run tests
export TEST_DATABASE_URL=postgresql+asyncpg://orbtest:orbtest-only@127.0.0.1:15432/orb_test
python -m pytest -q \
  --ignore=tests/test_process_breakout_integration.py \
  --ignore=tests/test_intelligence_export_integration.py
```

Integration tests in `tests/test_process_breakout_integration.py` and `tests/test_intelligence_export_integration.py` require a seeded database with specific test data and run locally only.

---

## CI/CD

| Workflow | Trigger | Output |
|----------|---------|--------|
| `backend-tests.yml` | Every push and PR | Unit tests + paper image build verification |
| `paper-release-signer.yml` | `workflow_dispatch` or via trigger file | Multi-arch image (arm64 + amd64), attested with build provenance, pushed to GHCR |
| `request-paper-release.yml` | Push to `.github/paper-release-request` | Automatically calls the signer workflow |
| `build-reader.yml` | Push to `main` | Builds and publishes `alt-backend-reader` |

**Publishing a new paper image:**
```bash
date > .github/paper-release-request
git add .github/paper-release-request
git commit -m "ci: request paper release"
git push
```

---

## Intelligence integration with alt-agi

The backend integrates with the alt-agi intelligence engine as a **candidate gate** — intelligence determines which symbols from the ORB top-20 list are eligible for breakout monitoring. It does not modify position sizing, entry timing, stop levels, or any other strategy mechanics.

### How it works

```
alt-agi intelligence engine
        │  Consumes: frozen candidate snapshot (top-20 by RVOL) via reader API
        │  Produces: re-ranked candidate list by intelligence conviction
        │
        └──► alt-backend-reader (read-only API)
                │  Publishes: session snapshots, candidates with OR data and content digests
                │
                └──► orb_worker fetches at candidate freeze time (09:35:30 ET)
                        │
                        │  Applies intelligence gate BEFORE entry window opens:
                        │  approved symbols → armed for breakout detection
                        │  doubtful symbols → excluded from watchlist (active_paper only)
                        │
                        │  For armed symbols: ALT-ORB-01 runs fully deterministically
                        │  Full baseline quantity, unchanged stops, unchanged exit rules
                        ▼
                        Order submission (strategy mechanics unchanged)
```

**Key design principle:** Intelligence answers "should this symbol be on today's watchlist?" — not "how much should we trade it?" For symbols that pass the intelligence gate, the strategy runs with its full mathematical integrity: 0.25% risk/trade, ATR-based stops, full portfolio heat calculations. Intelligence failure defaults to all 20 candidates proceeding (fail-open).

**What intelligence adds:** ORB identifies stocks with elevated opening RVOL — it cannot distinguish whether that volume is driven by a genuine catalyst (earnings surprise, sector news, unusual options flow) or noise (gap fill, low-quality pre-market activity). alt-agi's agentic capabilities answer this question using context that RVOL cannot see.

### Modes

| Mode | Behavior |
|------|---------|
| `disabled` | No intelligence fetched. All 20 RVOL-ranked candidates proceed. |
| `shadow` | Intelligence fetched and tiers recorded. All 20 candidates watched. No trade is affected. Attribution shows which tier each signal came from, enabling offline measurement of whether the gate would have improved results. |
| `active_paper` | Intelligence gate active. Doubtful-tier candidates excluded from breakout watchlist. For approved candidates, strategy runs identically to `disabled` mode — full size, same math. |

### Configuration

Add to the `orb-worker` environment in `compose.paper.yaml`:

```yaml
ALT_AGI_API_URL: http://alt-agi:8090        # alt-agi service address
ALT_AGI_API_TOKEN: ${ALT_AGI_API_TOKEN}      # shared bearer token
ALT_AGI_CONSUMER_MODE: shadow               # start with shadow; use active_paper after validation
ALT_AGI_GATE_THRESHOLD: 0.5                 # fraction of ranked candidates to approve (top half)
```

`ALT_AGI_GATE_THRESHOLD: 0.5` means the top 50% by intelligence rank are approved. Set to `0.0` to approve all (equivalent to disabled). Set to `0.3` to approve only the top 30%.

### Intelligence export API

The `alt-backend-reader` image provides the read-only FastAPI service that alt-agi consumes. It exposes ORB session snapshots, frozen candidate rankings with content digests, signal decisions, and attribution data through authenticated endpoints.

```bash
cp .env.reader.example .env.reader
# Edit .env.reader with POSTGRES_*, AGENT_API_KEY, ALTOGUARDA_PAPER_ACCOUNT_ID
podman-compose -f compose.reader.yaml up -d
```

The reader connects to the same PostgreSQL database using the `alt_paper_reader` role (read-only). It has no access to broker credentials or order submission.

### Attribution

Every breakout signal is recorded in `orb_decision_attribution` (migration `0068_intelligence_gate`) with:
- `intelligence_tier`: approved / doubtful / unranked — which tier the symbol was assigned at freeze time
- `watchlist_included`: whether the symbol was armed for breakout detection
- `baseline_quantity`: what the mathematical allocation computed
- `actual_quantity`: what was submitted (equals baseline for all armed symbols)
- `consumption_result`: GATE_APPROVED / GATE_EXCLUDED / SHADOW / DISABLED / FALLBACK

In `shadow` mode, both approved and doubtful signals are recorded, enabling measurement of: "did intelligence-doubtful signals underperform intelligence-approved signals?" This evidence drives the threshold decision before enabling `active_paper` mode.

---

## Safety guarantees

- **Live execution blocked in code.** `ALTOGUARDA_LIVE_EXECUTION_ENABLED=true` raises `ValueError` at config load — it cannot be enabled at runtime.
- **Account identity verified on startup.** The worker fetches account details from Alpaca and aborts if the account ID does not match `ALTOGUARDA_PAPER_ACCOUNT_ID`.
- **No unrelated position modifications.** Symbols held by other strategies or manual positions are detected and excluded from ORB entry eligibility.
- **Fail-safe holdings check.** If broker connectivity is unavailable when checking for unrelated holdings, the signal is quarantined rather than allowed.
- **Deterministic client order IDs.** Every broker submission uses a deterministic `client_order_id` derived from the session and symbol, enabling recovery of accepted orders after a lost network response without duplicate submission.
