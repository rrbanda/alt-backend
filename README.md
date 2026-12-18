# Altoguarda

**Autonomous paper trading that runs itself every market day.**

Altoguarda watches the US stock market open, identifies stocks breaking out of their opening price range with unusual volume, enters with a broker-side stop-loss attached to the order (no profit target — winners ride to the close), and closes everything before the bell. No human intervention required.

> **Paper trading only.** Real-money execution is permanently disabled in the code. This system trades on Alpaca's simulated account to validate the strategy before any live deployment.

---

## How It Works

```mermaid
graph LR
    A["8:50 AM<br/>Wake up"] --> B["Pre-market<br/>Find today's stocks"]
    B --> C["9:30–9:35 AM<br/>Watch the open"]
    C --> D["9:35 AM<br/>Pick top 20<br/>candidates"]
    D --> E["9:35–3:30 PM<br/>Trade breakouts"]
    E --> F["3:45 PM<br/>Close everything"]
    F --> G["4:05 PM<br/>Report results"]

    style A fill:#e3f2fd
    style C fill:#fff3e0
    style E fill:#e8f5e9
    style F fill:#fce4ec
```

**The daily cycle in plain English:**

1. **Find stocks to watch** — An AI-powered scanner (alt-agi) identifies stocks gapping up with high volume before market open. If the scanner is unavailable, the system uses the most liquid US stocks instead.

2. **Observe the opening range** — For the first 5 minutes of trading (9:30–9:35), the system records the high and low price for each stock. This range becomes the "breakout level."

3. **Trade breakouts** — When a stock's price breaks above its opening range high with elevated volume, the system enters a position with:
   - A **stop-loss** at the opening range low (limits downside), attached to the entry as an OTO leg
   - **No profit target** — winners are held to the EOD flatten (Zarattini et al.: low win rate, edge from large winners)
   - A **60-second confirmation** window to filter false breakouts

4. **Manage risk** — The system monitors all positions continuously, holds the opening-range-low stop until the stop or the end-of-day exit (the breakeven move is off live: `RULE_MANIFEST["breakeven_at_r"]` is `None`), and enforces a daily loss limit.

5. **Close before the bell** — 15 minutes before market close, all positions are liquidated. No overnight exposure.

---

## Strategy at a Glance

| What | Detail |
|------|--------|
| **Strategy** | Opening Range Breakout (ORB) — based on [Zarattini et al. 2024](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=4729284) |
| **Direction** | Long only |
| **Holding period** | Minutes to hours (always flat by close) |
| **Risk per trade** | 0.25% of account equity |
| **Daily loss limit** | $500 — flattens all positions if breached |
| **Exit** | Stop or EOD flatten only — no profit target (`exit_rule = stop_or_eod`, ADR-008) |
| **Universe** | Up to 30 US equities, ranked by relative volume |
| **Data feed** | IEX (paper) / SIP (production) via Alpaca |

---

## Safety Layers

The system has **five independent layers** preventing uncontrolled losses. Each layer catches what the one above missed:

```mermaid
graph TD
    L1["Layer 1: Broker-Side Stops<br/>Live at Alpaca — execute even if our system crashes"] --> L2
    L2["Layer 2: Periodic Reconciliation (every 30s)<br/>REST polling detects missing stops and replaces them"] --> L3
    L3["Layer 3: Risk Tick (every 15s)<br/>Checks P&L — flattens everything at -$500"] --> L4
    L4["Layer 4: Intraday Sweep (every 3 min)<br/>Compares broker state with DB — repairs drift"] --> L5
    L5["Layer 5: EOD Liquidation (3:45 PM)<br/>Closes ALL positions — no overnight exposure"]

    style L1 fill:#c8e6c9
    style L2 fill:#dcedc8
    style L3 fill:#fff9c4
    style L4 fill:#ffe0b2
    style L5 fill:#ffcdd2
```

Additional protections:
- **FOMC/CPI/NFP blackout** — No entries on ~32 high-impact economic release days per year
- **Bear regime detection** — SPY below 200-day SMA → position sizes halved
- **VIX stress check** — Elevated volatility → position sizes halved
- **Kill switch** — An operator can halt all trading and flatten instantly via one DB update
- **Crash recovery (F9)** — If the system restarts mid-session, it reconstructs state from the database and continues

---

## Architecture

```mermaid
graph TB
    subgraph "Intelligence (alt-agi)"
        AGI["alt-agi<br/>AI Pipeline"]
    end

    subgraph "Trading Engine"
        WORKER["orb-worker<br/>Strategy Executor"]
        API["api<br/>Dashboard REST"]
        READER["reader<br/>Export API"]
    end

    subgraph "Infrastructure"
        DB["PostgreSQL<br/>Authoritative Ledger"]
        ALPACA["Alpaca Paper API<br/>Broker"]
    end

    AGI -->|"Pre-market scan<br/>Intelligence tiers<br/>Market regime"| WORKER
    WORKER -->|"Trade outcomes"| AGI
    WORKER -->|"Orders, fills,<br/>WebSocket stream"| ALPACA
    WORKER -->|"Sessions, positions,<br/>P&L, signals"| DB
    API -->|"Read"| DB
    READER -->|"Export snapshots"| AGI
    READER -->|"Read"| DB

    style AGI fill:#e8eaf6
    style WORKER fill:#e8f5e9
    style DB fill:#fff3e0
    style ALPACA fill:#fce4ec
```

### Five Containers, Two Networks

| Container | Role | Port |
|-----------|------|------|
| **orb-worker** | Runs the trading strategy autonomously | — (no HTTP) |
| **api** | Dashboard REST API for monitoring | 18849 |
| **reader** | Read-only export API for alt-agi | 18851 |
| **db** | PostgreSQL 16 — authoritative trade ledger | internal |
| **alt-agi** | AI intelligence pipeline (scans, rankings, regime) | 8090 |

---

## Position Lifecycle

Every trade follows this state machine:

```mermaid
stateDiagram-v2
    [*] --> RESERVED: Capital locked
    RESERVED --> SUBMITTED: Entry order sent to Alpaca
    SUBMITTED --> PROTECTED: Fill confirmed, stop active
    SUBMITTED --> CANCELED: Entry unfilled (TTL expired)
    PROTECTED --> EXITING: EOD or stop triggered
    PROTECTED --> CLOSED: Stop or target filled
    EXITING --> CLOSED: Exit confirmed
    SUBMITTED --> RECOVERING: Lost network ack
    RECOVERING --> PROTECTED: Recovered via reconcile
    CLOSED --> [*]
    CANCELED --> [*]
```

---

## What Makes This Agentic

Traditional algorithmic trading is purely rule-based: fixed rules, fixed stocks, fixed parameters. Altoguarda adds an **AI agent layer** (alt-agi) that makes the system adaptive:

```mermaid
graph LR
    subgraph "Traditional Algo"
        R["Fixed Rules"] --> T1["Same trades<br/>every day"]
    end

    subgraph "Altoguarda (Agentic)"
        AI["AI Agent<br/>(alt-agi)"] --> SCAN["Finds today's<br/>best stocks"]
        AI --> RANK["Scores each<br/>stock's quality"]
        AI --> REGIME["Reads the<br/>market mood"]
        SCAN --> ENGINE["Trading<br/>Engine"]
        RANK --> ENGINE
        REGIME --> ENGINE
        ENGINE --> OUTCOME["Trade<br/>Results"]
        OUTCOME -->|"Feedback loop"| AI
    end

    style AI fill:#e8eaf6
    style ENGINE fill:#e8f5e9
    style OUTCOME fill:#fff3e0
```

**The AI agent contributes three things a rule-based system cannot:**

| Capability | What the agent does | What happens without it |
|-----------|--------------------|-----------------------|
| **Stock discovery** | Scans 200+ stocks pre-market, identifies catalyst-driven movers (FDA approvals, earnings gaps, sector momentum) | Falls back to the 30 most liquid stocks — misses the high-conviction setups |
| **Candidate scoring** | Ranks frozen candidates as `approved` or `doubtful` using market context, catalysts, and sentiment | All candidates trade at equal size — no differentiation |
| **Market regime** | Assesses whether today is bullish, neutral, or bearish with tail-risk detection | Uses only SPY SMA200 — a single lagging indicator |

**Every AI influence is a named, measured lever** (details: `docs/architecture.md`, CLAUDE.md):

| Lever | Direction | Measured by |
|---|---|---|
| doubtful tier / regime / predicted return / model haircut | reduce size only | per-entry `lever_effects` joined to realized P&L |
| eligibility exclusion, catalyst veto (SEC filings after 09:35) | skip only | nightly replay of the skipped breakouts (BAR_MODELED) |
| regime playbooks | propose only (experiment → replication → human-merged PR) | the experiment loop's proof card |

alt-agi's lever registry (`GET /v1/analytics/levers`) gives each lever a HELPS / HURTS /
COLLECTING verdict; the nightly **lever guard** opens a PR to switch off a lever that
hurts (a human merges it). `ALT_AGI_LEVERS_ENABLED=false` turns them all off.

**The feedback loop is what makes it truly agentic:**

After every trading session, the system publishes trade outcomes back to alt-agi. The AI agent uses these results to evaluate which of its predictions were correct, learns from mistakes, and adjusts its next-day rankings. Over time, the `approved` tier should concentrate on stocks that actually follow through on breakouts, and `doubtful` should catch false setups earlier.

This is not "set it and forget it" automation — it's a system that gets better at picking stocks through experience.

---

## alt-agi Integration Details

The system consumes three intelligence signals from alt-agi:

```mermaid
sequenceDiagram
    participant W as orb-worker
    participant A as alt-agi

    Note over W,A: Pre-market (8:50 AM)
    W->>A: GET /v1/premarket-scan
    A-->>W: 50 catalyst stocks (gap, RVOL, ATR)
    W->>A: GET /v1/intelligence (MarketRegimeAssessment)
    A-->>W: BULLISH/NEUTRAL/BEARISH + tail risk

    Note over W,A: OR Freeze (9:35 AM)
    W->>A: GET /v1/intelligence (CandidateRanking)
    A-->>W: approved/doubtful tiers + predicted_return

    Note over W,A: Session Close (4:05 PM)
    W->>A: POST /v1/snapshots (TRADE_OUTCOME)
    Note over A: Feeds debrief skill → learning loop
```

| Signal | Effect on Trading |
|--------|------------------|
| **Pre-market scan** | Builds catalyst-rich universe (vs. ADV fallback) |
| **MarketRegimeAssessment** | Folded into the single regime haircut (BEARISH 0.5, NEUTRAL 0.75, tail risk 0.5; min with local checks, floor 0.5) — `active_paper` only |
| **CandidateRanking tiers** | `doubtful` → 50% qty; `predicted_return_pct` scales approved size down only (≥ 0.8×, never up). AI levers: see docs/architecture.md |
| **TRADE_OUTCOME publish** | Closes the feedback loop — alt-agi learns from results |
| **Eligibility** (09:25 / 09:30) | Hard exclusions (halted, split near the session, …) removed before the freeze; refused as `ELIGIBILITY_EXCLUDED:*` |
| **Catalyst vetoes** (every 60 s after 09:35) | Negative SEC filings since the prior close skip a remaining candidate (`CATALYST_VETO:*`); debt-ambiguous filings are log-only |
| **DECISION / SIGNALS exports** | Per-entry `lever_effects` and every breakout's decision, imported post-close for the lever registry and the Operator Copilot |

All signals fail open — if alt-agi is unavailable, the system trades normally with local regime detection.

---

## Position Sizing Stack

Modifiers after allocation may only **reduce** size (`orb_sizing.compute_entry_size`).
Each fails open (1.0×) when unavailable:

```
Base quantity (from 6 capital constraints — includes the 0.25% per-trade risk budget)
  × Intel tier        (doubtful → 0.5×; AI lever, ALT_AGI_LEVERS_* can bypass it)
  × Regime haircut    max(0.5, min(SPY<SMA200 0.5, VIXY spike 0.5,
                                   alt-agi BEARISH 0.5 / NEUTRAL 0.75, alt-agi tail 0.5))
  × Predicted return  (approved: predicted_return_pct / 1.5, clamped to [0.8, 1.0] — reduce-only)
  × Model confidence  (active_paper, deterministic-only + heavy deployment → 0.85×)
  ─────────────────────────────────────────────
  → Final quantity    (invariant: ≤ base qty and planned risk ≤ risk budget; ≥ 5 shares)
```

alt-agi factors apply only in `active_paper`. The regime is re-fetched with every
tier fetch (09:35:30, 09:39:30, 10:30) because alt-agi publishes it at ~09:35 ET.

---

## Deployment

```bash
# Deploy a published image (idempotent; see ops/DEPLOYMENT.md)
ansible-playbook -i ansible/inventory.ini ansible/deploy.yml \
  --vault-password-file ~/.altoguarda-vault-pass \
  -e paper_image=ghcr.io/rrbanda/alt-backend-paper@sha256:<digest> \
  -e agi_image=ghcr.io/rrbanda/alt-agi@sha256:<digest>

# Stop (data volumes preserved)
ansible-playbook -i ansible/inventory.ini ansible/down.yml

# Monitor
podman logs -f orb-worker-orb-worker
```

**Trigger a new image build:**
```bash
date > .github/paper-release-request
git add . && git commit -m "ci: request paper release" && git push
```

See [`ops/DEPLOYMENT.md`](ops/DEPLOYMENT.md) for the complete deployment reference.

---

## Development

```bash
# Install
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev,research]"

# Unit tests (no DB, no Alpaca — ~12s, 1,188 tests)
python -m pytest -q \
  --ignore=tests/test_process_breakout_integration.py \
  --ignore=tests/test_intelligence_export_integration.py \
  -k "not (worker_and_exporter or content_digest_covers or attribution_readable)"

# Type check (strict, all of app/ and backtest/)
python -m mypy app/orb_*.py --ignore-missing-imports

# Lint
python -m ruff check app/
```

See [`CONTRIBUTING.md`](CONTRIBUTING.md) for the full contributor guide.

---

## Module Map

18 focused modules (16 split from a 3,900-line monolith, plus `orb_full_universe` and the observe-only `orb_event_risk_log`):

```mermaid
graph TD
    WORKER["orb_worker<br/>Session orchestrator"] --> SESSION["orb_session<br/>Universe + OR collection"]
    WORKER --> EOD["orb_eod<br/>EOD liquidation"]
    WORKER --> RESTORE["orb_restore<br/>F9 crash recovery"]
    WORKER --> CLEANUP["orb_cleanup<br/>Residual close"]

    SESSION --> SCAN["orb_scan<br/>Pre-market scan"]
    SESSION --> UNIVERSE["orb_universe<br/>ADV universe"]
    SESSION --> ORCOLL["orb_or_collection<br/>OR data + freeze"]

    ORCOLL --> ENTRY["orb_entry<br/>Breakout handler"]
    ENTRY --> SIGNAL["orb_signal<br/>Validation + pricing"]
    ENTRY --> PERSIST["orb_persist_entry<br/>DB writes"]

    ENTRY --> STOPS["orb_stops<br/>Stop/target/breakeven"]
    ENTRY --> FILLS["orb_fills<br/>Fill events"]
    FILLS --> MONITOR["orb_monitor<br/>Reconciliation"]

    ENTRY --> RISK["orb_risk<br/>Kill switch + limits"]

    SESSION --> FULLU["orb_full_universe<br/>Opt-in full-universe RVOL"]
    SESSION --> EVRISK["orb_event_risk_log<br/>Observe-only event risk"]

    UTILS["orb_utilities<br/>Shared helpers"]

    style WORKER fill:#bbdefb
    style ENTRY fill:#c8e6c9
    style RISK fill:#ffcdd2
    style UTILS fill:#f5f5f5
```

See [`docs/module-map.md`](docs/module-map.md) for routing tables and the full import DAG.

---

## Documentation

| Document | For whom | Contents |
|----------|----------|---------|
| [`CLAUDE.md`](CLAUDE.md) | AI coding agents | Invariants, patterns, skill routing |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | Developers | Dev setup, test tiers, PR checklist |
| [`docs/architecture.md`](docs/architecture.md) | Engineers | Session lifecycle, concurrency, state machines |
| [`docs/module-map.md`](docs/module-map.md) | Engineers | 16-module routing, import DAG |
| [`docs/data-model.md`](docs/data-model.md) | Engineers | DB schema, FK ordering |
| [`docs/runbook.md`](docs/runbook.md) | Operators | On-call reference, failure scenarios |
| [`docs/testing-guide.md`](docs/testing-guide.md) | Developers | Two-tier tests, mock patterns |
| [`ops/DEPLOYMENT.md`](ops/DEPLOYMENT.md) | Operators | Authoritative deployment reference |
| [`STRATEGIES.md`](STRATEGIES.md) | Product | Strategy comparison (ORB vs MOM) |

---

## CI/CD Pipeline

```mermaid
graph LR
    PUSH["git push"] --> TESTS["Backend Tests<br/>ruff + mypy + 1,188 tests"]
    PUSH --> READER["Build Reader Image"]
    TESTS --> |pass| PAPER["Build Paper Image<br/>(ARM64 + multi-arch)"]
    PAPER --> GHCR["Push to GHCR"]
    GHCR --> DEPLOY["Operator deploys digest<br/>(ansible/deploy.yml)"]
    DEPLOY --> SMOKE["Functional Tests<br/>(ansible/test.yml)"]

    style TESTS fill:#e8f5e9
    style PAPER fill:#e3f2fd
    style DEPLOY fill:#fff3e0
```

---

## License

[MIT](LICENSE)
