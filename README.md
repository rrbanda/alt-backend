# Altoguarda

**Autonomous paper trading that runs itself every US market day.**

Altoguarda trades one strategy, **ALT-ORB-01**, an opening range breakout. Each morning it
builds a watchlist, records every stock's first five minutes of trading, and buys breakouts
above that range on elevated volume. Every entry carries a broker-side stop at the range low.
There is no profit target: winners ride, and everything is flat before the close. No human
action is needed on a trading day.

> **Paper trading only.** Orders go to an Alpaca paper (simulated) account. Live execution
> is permanently disabled: `ALTOGUARDA_LIVE_EXECUTION_ENABLED=true` makes the service refuse
> to start.

---

## A trading day

```mermaid
graph LR
    A["08:00<br/>Wake, pre-market prep"] --> B["09:25<br/>Freeze universe"]
    B --> C["09:30–09:35<br/>Record opening range"]
    C --> D["09:35:30<br/>Freeze top 20 candidates"]
    D --> E["until 15:30<br/>Trade breakouts"]
    E --> F["15:45<br/>Flatten everything"]
    F --> G["~16:05<br/>Session summary"]
```

1. **Build the universe (pre-market).** alt-agi's pre-market scan supplies catalyst-driven
   stocks. If fewer than 20 stocks qualify, the list is topped up from the most liquid US
   stocks (ADV-based). If alt-agi is down, the liquid-stock universe is used alone. Filters:
   price ≥ $5, average daily volume ≥ 1M shares, ATR ≥ $0.50. The universe freezes at 09:25 ET.
2. **Record the opening range (09:30–09:35).** The high and low of the first five minutes set
   each stock's breakout level and stop level.
3. **Rank and freeze (09:35:30).** The 20 strongest candidates by relative volume are frozen
   for the session (IEX streams at most 30 symbols).
4. **Trade breakouts.** When price breaks above the range high, the move must hold through a
   60-second candle confirmation. The entry is a limit order (a market order for the ETF floor
   candidates) with an attached OTO stop at the range low. Unfilled entries are cancelled after 60 s (600 s for a retest). No new entries
   are taken in the last 30 minutes.
5. **Exit.** A position closes when its stop fills or at the end-of-day flatten, 15 minutes
   before the close (early-close days included). There is no profit target and no breakeven
   move (`exit_rule = stop_or_eod`).

---

## Strategy at a glance

| | |
|---|---|
| Strategy | Opening range breakout after [Zarattini et al. 2024](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=4729284) |
| Direction | Long only |
| Holding period | Minutes to hours; always flat by the close |
| Risk per trade | 0.25% of account equity; 2% portfolio risk cap |
| Daily loss limit | $500 realized + unrealized; a breach blocks entries and flattens all positions |
| Max open positions | 20 |
| Minimum position | 5 shares |
| Market data | Alpaca IEX real-time feed (paper plan); daily bars from historical SIP |
| Version | `ALT-ORB-01.1.0.0` (`app/research/alt_orb.py`, `RULE_MANIFEST`) |

---

## Safety

Five independent layers stop losses from running unchecked:

| Layer | Cadence | What it does |
|---|---|---|
| Broker-side stops | always | Every fill is protected by a stop held at Alpaca, which works even if the worker is down |
| Reconciliation | every 30 s | Compares each position with the broker and restores a missing stop; a position stuck in RECOVERING for 2 minutes is released or emergency-closed |
| Risk tick | every 15 s | Tracks realized + unrealized P&L against the daily loss limit; stale inputs block new entries |
| Broker/DB sweep | every 3 min | Repairs drift between Alpaca and the database, and closes untracked holdings |
| End-of-day flatten | 15 min before close | Exits every position; no overnight exposure |

More guards:

- **Macro blackout:** no new entries on FOMC, CPI and NFP release days (31–32 days a year).
- **Regime sizing:** SPY below its 200-day average, or a VIX stress spike, halves new
  position sizes. Combined with alt-agi's regime, the cut never goes below 0.5×.
- **Kill switch:** one row in `orb_controls` halts entries or flattens everything.
- **Crash recovery:** after a restart mid-session, state is rebuilt from PostgreSQL and the
  session continues. Per-position failures are isolated.
- **Idempotent orders:** deterministic client order IDs, an advisory lock per session, and
  inserts in FK order (signal → position → reservation → command).

---

## How alt-agi fits in

[alt-agi](https://github.com/rrbanda/alt-agi) is the intelligence service. It never places
orders. The worker reads its deterministic outputs and applies them as **levers**, each of
which can only shrink a position or skip a trade:

| Lever | Effect | Input |
|---|---|---|
| `doubtful_sizing` | 0.5× size | CandidateRanking tier `doubtful` |
| `regime_sizing` | 0.75× (NEUTRAL) or 0.5× (BEARISH / tail risk); floor 0.5× together with the local checks | MarketRegimeAssessment |
| `predicted_return_scaling` | 0.8×–1.0× for approved candidates; never grows | `predicted_return_pct` |
| `model_haircut` | 0.85× when only the deterministic model is available | model tier |
| `eligibility_exclusion` | skip (halted, illiquid, split within two sessions) | eligibility at 09:25 and 09:35 |
| `catalyst_veto` | skip a remaining candidate after a negative SEC filing | polled every 60 s after 09:35 |

- **Floor:** an AI cut never removes an entry. It can shrink an entry only to the 5-share
  minimum.
- **Records:** every lever's effect is stored per decision (`lever_effects`).
- **Feedback:** after the close the worker publishes `TRADE_OUTCOME`, and alt-agi imports the
  executions, decisions and signals. Its lever registry (`GET /v1/analytics/levers`) rates
  each lever HELPS, HURTS or COLLECTING. The nightly lever guard (`backtest/lever_guard.py`)
  opens a pull request to switch off a lever that hurts; a human merges it.
- **Switches:** `ALT_AGI_LEVERS_ENABLED=false` turns every lever off;
  `ALT_AGI_LEVERS_DISABLED=<ids>` turns off individual levers.
- **Fail-open:** every input fails open. If alt-agi is unavailable, the strategy trades on
  its own rules.

Regime playbooks (session-level changes to the entry cutoff, EOD start or breakeven) are
proposals only. They come from the nightly experiment loop as backtest-validated pull
requests, and `RULE_MANIFEST["regime_playbooks"]` is empty unless one has been merged.

---

## Position sizing

```
Allocation (6 capital constraints, including the 0.25% risk budget)
  × doubtful tier        0.5×
  × regime               max(0.5, min(SPY<SMA200 0.5, VIX stress 0.5, alt-agi regime))
  × predicted return     0.8×–1.0×  (approved only)
  × model haircut        0.85×      (deterministic-only)
  → risk-budget cap
  = final quantity       never above the allocation; AI cuts stop at 5 shares
```

Code: `app/orb_sizing.py` (`compute_entry_size`).

---

## Position lifecycle

```mermaid
stateDiagram-v2
    [*] --> RESERVED: capital reserved
    RESERVED --> SUBMITTED: entry order at Alpaca
    RESERVED --> CANCELED: never sent (EOD / late gate)
    SUBMITTED --> PROTECTED: filled, stop working
    SUBMITTED --> CANCELED: unfilled (TTL)
    SUBMITTED --> REJECTED: broker rejection
    SUBMITTED --> RECOVERING: lost acknowledgement
    RECOVERING --> SUBMITTED: order adopted by reconcile
    RECOVERING --> CANCELED: order never reached Alpaca
    PROTECTED --> EXITING: EOD market exit
    PROTECTED --> CLOSED: stop filled
    EXITING --> CLOSED: exit filled
    CLOSED --> [*]
    CANCELED --> [*]
    REJECTED --> [*]
```

---

## Architecture

```mermaid
graph TB
    subgraph browser["Operator (this Mac)"]
        UI["alt-ui<br/>dashboard :3000"]
    end
    subgraph paper["altoguarda-paper network"]
        WORKER["orb-worker<br/>strategy"]
        API["api<br/>REST :18849"]
        READER["reader<br/>export :18851"]
        DB[("PostgreSQL 16")]
        MAINT["db-maintenance<br/>backups"]
    end
    subgraph bridge["intelligence-bridge network"]
        AGI["alt-agi :8090"]
        HERMES["hermes<br/>agent tier"]
        PROM["prometheus"]
        AM["alertmanager"]
    end
    ALPACA["Alpaca paper API"]

    WORKER --> ALPACA
    WORKER --> DB
    WORKER --> AGI
    API --> DB
    READER --> DB
    AGI --> READER
    AGI --> HERMES
    PROM --> AGI
    PROM --> WORKER
    AM --> AGI
    UI --> API
    UI --> AGI
    MAINT --> DB
```

| Pod | Role | Host port (127.0.0.1) |
|---|---|---|
| `orb-worker` | Runs the strategy | 18852 (health/metrics) |
| `api` | REST API: health, market data, watchlists, live session, intelligence export (41 paths) | 18849 |
| `alt-backend-reader` | Read-only export API for alt-agi | 18851 |
| `db` | PostgreSQL 16, the authoritative ledger (11 `orb_*` tables) | 18855 |
| `db-maintenance` | Nightly backups, retention, off-site copy | — |
| `alt-agi` | Intelligence service ([rrbanda/alt-agi](https://github.com/rrbanda/alt-agi)) | 8090 |
| `hermes` | alt-agi's agent tier (advisory, off the order path) | — |
| `prometheus`, `alertmanager` | Metrics and alerts (alerts post to alt-agi) | 18854 (Prometheus) |
| `alt-ui` | Operator dashboard ([rrbanda/alt-ui](https://github.com/rrbanda/alt-ui)) | 3000 |

---

## Deployment

One idempotent playbook converges the whole stack on the Mac, using images pinned by digest
and credentials from the encrypted vault. It refuses to run between 07:30 and 16:15 ET on
weekdays. CI only builds images; it never deploys.

```bash
ansible-playbook -i ansible/inventory.ini ansible/deploy.yml \
  --vault-password-file ~/.altoguarda-vault-pass \
  -e paper_image=ghcr.io/rrbanda/alt-backend-paper@sha256:<digest> \
  -e reader_image=ghcr.io/rrbanda/alt-backend-reader@sha256:<digest> \
  -e agi_image=ghcr.io/rrbanda/alt-agi@sha256:<digest> \
  -e ui_image=ghcr.io/rrbanda/alt-ui@sha256:<digest> \
  -e hermes_image=docker.io/nousresearch/hermes-agent@sha256:<digest> \
  -e prometheus_image=docker.io/prom/prometheus@sha256:<digest> \
  -e alertmanager_image=docker.io/prom/alertmanager@sha256:<digest>
```

- Add `--check` to preview the run. A converged stack reports `changed=0`, and re-running
  with the same inputs is a no-op.
- Each run recreates only the pods whose inputs changed, takes a verified database backup
  before the api (which runs migrations) is recreated, and verifies image provenance (signed GitHub build attestations) for the paper,
  reader, alt-agi and alt-ui images.
- To stop the stack and keep its data: `ansible-playbook -i ansible/inventory.ini ansible/down.yml`.
- Full reference: [`ops/DEPLOYMENT.md`](ops/DEPLOYMENT.md).

**Images**

| Image | Built by |
|---|---|
| `alt-backend-paper` (worker + api) | `.github/workflows/paper-release-signer.yml`, on request: `date > .github/paper-release-request`, commit, push |
| `alt-backend-reader` | `.github/workflows/build-reader.yml`, every push to `main` |
| `alt-agi`, `alt-ui` | their own repositories' workflows |

---

## Development

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev,research,backtest]"

# Unit tests: no database, no broker (~25 s)
python -m pytest -q \
  --ignore=tests/test_process_breakout_integration.py \
  --ignore=tests/test_intelligence_export_integration.py \
  -k "not (worker_and_exporter or content_digest_covers or attribution_readable)"

# Add the database-backed tests (as CI runs them)
TEST_DATABASE_URL=postgresql+asyncpg://<user>:<pw>@127.0.0.1:5432/<name>_test python -m pytest -q ...

python -m mypy app/ backtest/                          # strict; no per-module exemptions
python -m ruff check app/ tests/ backtest/ scripts/ ops/
```

Each push to `main` must pass the following CI gates (`.github/workflows/backend-tests.yml`):

- ruff with `E, F, I, UP, B, C901, BLE`: complexity ≤ 15, and every broad `except` either
  narrows, re-raises, logs a traceback, or states why it fails open;
- strict mypy;
- about 1,900 tests, with ≥ 60% coverage of `app/`.

`tests/characterization/` pins the order path (`process_breakout_signal`,
`reconcile_position`, crash recovery) line for line.

Database migrations live in `migrations/` (Alembic). They are written by hand; there are no
ORM models. See [`CONTRIBUTING.md`](CONTRIBUTING.md).

---

## Code map

`app/orb_*.py`, 19 modules:

| Module | Responsibility |
|---|---|
| `orb_worker` | Session orchestrator, daily scheduler |
| `orb_session` | Universe build, opening-range branch, eligibility, intel-tier and catalyst-veto polls |
| `orb_scan`, `orb_universe`, `orb_full_universe` | Pre-market scan, ADV universe and baselines, opt-in full-universe RVOL |
| `orb_or_collection` | Opening-range collection and candidate freeze |
| `orb_entry`, `orb_signal`, `orb_sizing`, `orb_persist_entry` | Breakout handling, validation and pricing, sizing and levers, entry writes |
| `orb_stops`, `orb_fills`, `orb_monitor` | Stop protection and emergency close, fill events, reconciliation |
| `orb_risk` | Kill switch, entry gate, loss limit, halts, broker/DB sweep |
| `orb_eod`, `orb_restore`, `orb_cleanup` | End-of-day flatten, crash recovery, prior-session residuals |
| `orb_event_risk_log`, `orb_utilities` | Observe-only event-risk record, shared helpers |

`backtest/` holds the backtest engine (which reuses the live entry and sizing code), the
nightly experiment runner, drift monitoring and the lever guard.

---

## Documentation

| Document | Contents |
|---|---|
| [`ops/DEPLOYMENT.md`](ops/DEPLOYMENT.md) | Authoritative deployment reference |
| [`docs/runbook.md`](docs/runbook.md) | Operator runbook and failure scenarios |
| [`docs/architecture.md`](docs/architecture.md) | Session lifecycle, concurrency, AI levers |
| [`docs/module-map.md`](docs/module-map.md) | Module ownership, routing, import graph |
| [`docs/data-model.md`](docs/data-model.md) | Schema, FK order, state machine |
| [`docs/testing-guide.md`](docs/testing-guide.md) | Test tiers and mock patterns |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | Developer workflow |
| [`CLAUDE.md`](CLAUDE.md) | Invariants and rules for AI coding agents |
| [`STRATEGIES.md`](STRATEGIES.md) | Strategy inventory and history |
| [`CHANGELOG.md`](CHANGELOG.md) | Release notes |

---

## License

[MIT](LICENSE)
