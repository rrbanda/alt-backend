# ALT-ORB-01 Container Deployment

This document is the authoritative reference for deploying the backend.

---

## Architecture — What runs and why

```
┌─────────────────── same OCI image ──────────────────────┐
│  ghcr.io/rrbanda/alt-backend-paper:<sha>                │
│                                                          │
│  CMD: api         → FastAPI REST (port 8000)            │
│  CMD: orb-worker  → ALT-ORB-01 trading executor        │
│  CMD: migrate     → alembic upgrade head (exits)        │
└──────────────────────────────────────────────────────────┘

┌─────────────────── separate image ──────────────────────┐
│  ghcr.io/rrbanda/alt-backend-reader:<sha>               │
│                                                          │
│  Read-only intelligence export API for alt-agi          │
│  Connects to the same postgres as the trading backend   │
└──────────────────────────────────────────────────────────┘

Both images share one authoritative postgres database.
```

---

## Prerequisites (one-time, per machine)

```bash
# 1. Create the egress network (outbound to Alpaca, IEX WebSocket)
podman network create alpaca-egress

# 2. Create the internal postgres network (if not already created by compose)
#    compose.paper.orb.yaml creates 'default' (internal) automatically.

# 3. Create the secrets directory
mkdir -p /path/to/secrets
chmod 700 /path/to/secrets

# 4. Write secret files (one value per file, no trailing newline)
echo -n "STRONG_DB_ADMIN_PASSWORD"   > /path/to/secrets/db_admin
echo -n "EXECUTOR_ROLE_PASSWORD"     > /path/to/secrets/executor_db
echo -n "READER_ROLE_PASSWORD"       > /path/to/secrets/read_db
echo -n "YOUR_ALPACA_API_KEY_ID"     > /path/to/secrets/broker_key
echo -n "YOUR_ALPACA_API_SECRET"     > /path/to/secrets/broker_secret
echo -n "YOUR_ALPACA_ACCOUNT_NUMBER" > /path/to/secrets/broker_number
chmod 600 /path/to/secrets/*
```

---

## Environment variables (create a .env file)

```bash
# Copy the template
cp .env.example .env.paper.orb

# Then set these values:
PAPER_IMAGE=ghcr.io/rrbanda/alt-backend-paper@sha256:<current-digest>
SECRET_DIR=/path/to/secrets
PAPER_EGRESS_NETWORK=alpaca-egress
API_PORT=18849

# Required — ORB trading authorization
ALTOGUARDA_PAPER_AUTONOMOUS_APPROVED=true
ALTOGUARDA_PAPER_ACCOUNT_ID=<verified-alpaca-paper-account-uuid>
ALTOGUARDA_PAPER_MARKET_DATA_FEED=iex

# Recommended — stop after this cumulative loss per session
ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD=500

# Intelligence integration (optional but strongly recommended)
# Start alt-agi first, then set:
AGENT_API_KEY=<shared-bearer-token>          # same token in both stacks
ALT_AGI_API_URL=http://alt-agi:8090          # or container/host name
ALT_AGI_CONSUMER_MODE=shadow                 # shadow first, active_paper after validation
INTELLIGENCE_NETWORK=intelligence-bridge     # podman network create intelligence-bridge
```

**DATA_VOLUME note:** For a **fresh deployment** (no existing DB), skip DATA_VOLUME
and remove the `external: true` from the volumes section — compose will create a
new volume automatically. For an **existing commissioned DB**, find the volume name:
```bash
podman volume ls | grep data
```

---

## First-time deployment (fresh database)

```bash
# 1. Pull the latest image
podman pull ghcr.io/rrbanda/alt-backend-paper@sha256:<current-digest>

# 2. Start db + migrate + init-db (roles + schema applied automatically)
podman-compose -f compose.paper.orb.yaml up db migrate init-db

# Wait for init-db to exit successfully, then:

# 3. Apply observer schema (needs Alpaca account data — one-time commissioning)
#    This creates the risk_capture schema used by the observer service.
#    You need: epoch_ref (from pilot_risk_epochs), native_id (Alpaca account ID),
#              desk_id (UUID of the account row in accounts table)
podman exec <db-container> psql -U postgres -d observer \
  -v epoch_ref=<ref> -v native_id=<alpaca-acct-id> -v desk_id=<desk-uuid> \
  -f /tmp/observer.sql   # copy from ops/portable/observer.sql first

# 4. Start the full stack
podman-compose -f compose.paper.orb.yaml up -d
```

## Restarting on existing commissioned database

```bash
# Just bring up the stack — migrate and init-db are idempotent
podman-compose -f compose.paper.orb.yaml up -d
```

---

## Reader API deployment (for alt-agi)

The reader connects to the SAME postgres as the trading backend.

```bash
# Set in .env.reader:
POSTGRES_HOST=<db-container-or-hostname>
POSTGRES_DB=observer
POSTGRES_USER=alt_paper_reader
POSTGRES_PASSWORD=<same as reader_password in secrets>
ENVIRONMENT=paper
INSTALLATION_ID=local-strategy-shadow
ALTOGUARDA_PAPER_ACCOUNT_ID=<alpaca-paper-account-uuid>
AGENT_API_KEY=<shared token with alt-agi>
NETWORK_NAME=alpharadar-basic-observe   # or the actual network name

podman-compose -f compose.reader.yaml up -d
```

---

## Intelligence integration (alt-agi)

The orb-worker can consume intelligence from alt-agi to gate candidates by catalyst quality and use a catalyst-first pre-market universe instead of the ADV top-30.

**Setup:**
```bash
# 1. Create the intelligence bridge network (once)
podman network create intelligence-bridge

# 2. Start alt-agi (joins the intelligence-bridge network automatically)
cd /path/to/alt-agi
podman-compose up -d alt-agi

# 3. Set env vars in .env.paper.orb (see above)
# 4. Start the trading stack — reader and orb-worker connect automatically
podman-compose -f compose.paper.yaml up -d
```

**Validation (run after first session):**
```bash
# Check intelligence tiers were assigned (shadow mode — no gating yet)
podman exec <db-container> psql -U alt_paper_reader -d observer -XAt \
  -c "SELECT symbol, intelligence_tier, consumption_result, decision_timestamp
      FROM orb_decision_attribution ORDER BY decision_timestamp DESC LIMIT 10"

# When tiers look correct, switch to active_paper mode:
# ALT_AGI_CONSUMER_MODE=active_paper
```

---

## Compose files — Three canonical files

| File | Use |
|------|-----|
| `compose.paper.yaml` | **Production** — db + setup-db (exits) + api + orb-worker |
| `compose.dev.yaml` | Local development — fresh postgres, no secrets needed |
| `compose.reader.yaml` | Intelligence reader sidecar — connects to same db as trading |

The `archive/` directory preserves the old compose variants for reference.
They are not used in deployment.

---

## GitHub Actions — What each workflow does

| Workflow | Trigger | Produces |
|----------|---------|---------|
| `backend-tests.yml` | every push/PR | Runs unit tests; builds + verifies both images |
| `paper-release-signer.yml` | `workflow_dispatch` or via caller | Builds multi-arch paper image (arm64+amd64), tests on ARM64, publishes to GHCR with provenance attestation |
| `request-paper-release.yml` | push to `.github/paper-release-request` | Calls the signer automatically on main |
| `build-reader.yml` | push to main | Builds and publishes `alt-backend-reader` image |

### Getting a new paper image

```bash
# Option A: Trigger via file (automatic release pipeline)
date > .github/paper-release-request
git add .github/paper-release-request && git commit -m "ci: request paper release" && git push

# Option B: Manual trigger
gh workflow run "Isolated Paper release signer" --ref main
```

---

## Verifying a running deployment

```bash
# Worker is running
podman ps | grep orb-worker

# Worker reached Alpaca successfully
podman logs altoguarda-orb-worker | grep -E "calendar|sleeping|AUTHORIZED"

# DB migration is current
podman exec <db-container> psql -U observer -d observer -XAt \
  -c "SELECT version_num FROM alembic_version"
# Expected: 0068_intelligence_gate

# DB roles exist
podman exec <db-container> psql -U observer -d observer -XAt \
  -c "SELECT rolname FROM pg_roles WHERE rolname LIKE 'alt_paper_%' ORDER BY rolname"

# API health
curl -s http://127.0.0.1:18849/api/v1/health | jq
```

---

## Images summary

| Image | Registry | Used by |
|-------|----------|---------|
| `alt-backend-paper` | `ghcr.io/rrbanda/alt-backend-paper` | Trading: db-migrate, api, orb-worker |
| `alt-backend-reader` | `ghcr.io/rrbanda/alt-backend-reader` | Intelligence: reader API for alt-agi |

Both are multi-platform (linux/arm64 + linux/amd64) as of commit `089a74d`.

Live execution is permanently disabled. `ALTOGUARDA_LIVE_EXECUTION_ENABLED=true`
raises a `ValueError` at config load time.
