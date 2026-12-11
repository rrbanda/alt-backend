#!/usr/bin/env bash
# ALT-ORB-01 paper trading stack — podman kube play deployment
# All images pulled from GHCR (GitHub Container Registry). No local builds.
#
# Usage:
#   bash kube/apply.sh              # auto-detects latest paper image from GHCR
#   bash kube/apply.sh --down       # tear down stack (data preserved)
#
# PAPER_IMAGE can be overridden if you need a specific digest:
#   PAPER_IMAGE="ghcr.io/rrbanda/alt-backend-paper@sha256:<digest>" bash kube/apply.sh
#
# Reader + alt-agi always use :latest (CI-updated on every push to main).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

GREEN='\033[0;32m'; YELLOW='\033[1;33m'; RED='\033[0;31m'; NC='\033[0m'
info()  { echo -e "${GREEN}[apply]${NC} $*"; }
warn()  { echo -e "${YELLOW}[warn]${NC}  $*"; }
die()   { echo -e "${RED}[fail]${NC}  $*" >&2; exit 1; }
step()  { echo -e "\n${GREEN}══ $* ══${NC}"; }

# ── Teardown ───────────────────────────────────────────────────────────────────
if [[ "${1:-}" == "--down" ]]; then
    info "Tearing down full altoguarda stack..."
    for tmp in /tmp/altoguarda_services_applied.yaml /tmp/altoguarda_db.yaml /tmp/altoguarda_agi.yaml; do
        [[ -f "$tmp" ]] && podman kube play --down "$tmp" 2>/dev/null || true
    done
    for pod in api orb-worker alt-backend-reader db alt-agi; do
        podman pod rm -f "$pod" 2>/dev/null || true
    done
    for s in altoguarda-db-env altoguarda-api-env altoguarda-worker-env altoguarda-reader-env altoguarda-pgpassword-env altoguarda-agi-runtime-env; do
        podman secret rm "$s" 2>/dev/null || true
    done
    # Remove anonymous volumes (random SHA-named orphans from kube play side effects).
    # Preserves the two authoritative named data volumes explicitly.
    KEEP="altoguarda-paper-data|alt-agi-data"
    ORPHANS=$(podman volume ls --format "{{.Name}}" 2>/dev/null | grep -Ev "^($KEEP)$" || true)
    if [[ -n "$ORPHANS" ]]; then
        info "Removing orphan volumes: $(echo "$ORPHANS" | wc -l | tr -d ' ') found"
        echo "$ORPHANS" | xargs podman volume rm 2>/dev/null || true
    fi
    info "Stack stopped. Data volumes preserved:"
    info "  altoguarda-paper-data  — PostgreSQL data"
    info "  alt-agi-data           — ALT-AGI DuckDB"
    info ""
    info "To destroy DB data:  podman volume rm altoguarda-paper-data"
    info "To destroy AGI data: podman volume rm alt-agi-data"
    exit 0
fi

# ── Resolve PAPER_IMAGE ───────────────────────────────────────────────────────
# If PAPER_IMAGE is not set, auto-detect the latest signed image from GHCR.
# The paper image is published by paper-release-signer CI (qualified + attested).
PAPER_IMAGE="${PAPER_IMAGE:-}"
if [[ -z "$PAPER_IMAGE" ]]; then
    info "PAPER_IMAGE not set — auto-detecting latest from GHCR..."
    if ! command -v gh &>/dev/null; then
        die "gh CLI not found. Either install it or set PAPER_IMAGE manually:
  export PAPER_IMAGE=ghcr.io/rrbanda/alt-backend-paper@sha256:<digest>"
    fi
    LATEST_DIGEST=$(gh api "users/rrbanda/packages/container/alt-backend-paper/versions?per_page=1" \
        --jq '.[0].name' 2>/dev/null || true)
    if [[ -z "$LATEST_DIGEST" ]] || [[ "$LATEST_DIGEST" == "null" ]]; then
        die "Could not fetch latest paper image from GHCR. Set PAPER_IMAGE manually:
  export PAPER_IMAGE=ghcr.io/rrbanda/alt-backend-paper@sha256:<digest>
  (Get digest from: gh api users/rrbanda/packages/container/alt-backend-paper/versions --jq '.[0].name')"
    fi
    PAPER_IMAGE="ghcr.io/rrbanda/alt-backend-paper@${LATEST_DIGEST}"
    info "Auto-detected: $PAPER_IMAGE"
fi

# Fixed GHCR images for reader and alt-agi (always :latest, CI-updated on every push)
READER_IMAGE="ghcr.io/rrbanda/alt-backend-reader:latest"
AGI_IMAGE="ghcr.io/rrbanda/alt-agi:latest"

# ── 1. Pull all images from GHCR ──────────────────────────────────────────────
step "1. Pull images from GHCR"
info "Paper image: $PAPER_IMAGE"
info "Reader image: $READER_IMAGE"
info "AGI image:    $AGI_IMAGE"

podman pull "$PAPER_IMAGE" || die "Failed to pull paper image — check PAPER_IMAGE and GHCR access"
podman pull "$READER_IMAGE" || die "Failed to pull reader image"
podman pull "$AGI_IMAGE"    || die "Failed to pull alt-agi image"
info "All images pulled"

# ── 2. Networks ────────────────────────────────────────────────────────────────
step "2. Networks"
for net in altoguarda-paper intelligence-bridge; do
    if podman network exists "$net" 2>/dev/null; then
        info "Network exists: $net"
    else
        podman network create "$net" && info "Network created: $net"
    fi
done

# ── 3. Secrets ─────────────────────────────────────────────────────────────────
step "3. Secrets"

read_secret() {
    local name="$1"
    local value
    value=$(podman secret inspect --showsecret "$name" --format '{{.SecretData}}' 2>/dev/null | tr -d '\n')
    [[ -n "$value" ]] || die "Cannot read secret '$name'. Run: podman secret ls"
    printf '%s' "$value"
}

info "Reading credentials from existing podman secrets..."
DB_ADMIN=$(read_secret "alpharadar-basic-observe-postgres-password")
EXECUTOR_DB=$(read_secret "alt-paper-executor-db")
READER_DB=$(read_secret "alt-paper-reader-db")
BROKER_KEY=$(read_secret "alpharadar-paper-conformance-alpaca-key-id")
BROKER_SECRET_VAL=$(read_secret "alpharadar-paper-conformance-alpaca-secret-key")
BROKER_NUMBER=$(read_secret "alpharadar-paper-conformance-alpaca-expected-account-number")

AGENT_API_KEY=""
for cand in "alpharadar-strategy-shadow-hermes-api-key" "alt-agi-api-token" "agent-api-key"; do
    val=$(podman secret inspect --showsecret "$cand" --format '{{.SecretData}}' 2>/dev/null | tr -d '\n' || true)
    if [[ -n "$val" ]]; then AGENT_API_KEY="$val"; info "agent_api_key from: $cand"; break; fi
done
if [[ -z "$AGENT_API_KEY" ]]; then
    AGENT_API_KEY="${AGENT_API_KEY_VALUE:-placeholder-set-agent-api-key}"
    warn "AGENT_API_KEY not found in podman secrets — using placeholder."
fi

# Remove old kube-managed secrets before recreating
for s in altoguarda-db-env altoguarda-api-env altoguarda-worker-env altoguarda-reader-env altoguarda-pgpassword-env altoguarda-agi-runtime-env; do
    podman secret rm "$s" 2>/dev/null || true
done

export DB_ADMIN EXECUTOR_DB READER_DB BROKER_KEY BROKER_SECRET_VAL BROKER_NUMBER AGENT_API_KEY SCRIPT_DIR
python3 - <<'PYEOF'
import yaml, os
D = os.environ
docs = [
    {'apiVersion':'v1','kind':'Secret','metadata':{'name':'altoguarda-db-env'},
     'stringData':{
         'POSTGRES_PASSWORD':D['DB_ADMIN'],
         'ALPHARADAR_BASIC_OBSERVE_POSTGRES_PASSWORD':D['DB_ADMIN'],
         'ALT_PAPER_EXECUTOR_DB':D['EXECUTOR_DB'],
         'ALT_PAPER_READER_DB':D['READER_DB'],
     }},
    {'apiVersion':'v1','kind':'Secret','metadata':{'name':'altoguarda-api-env'},
     'stringData':{'POSTGRES_PASSWORD':D['READER_DB'],'AGENT_API_KEY':D['AGENT_API_KEY'],'ALT_AGI_API_TOKEN':D['AGENT_API_KEY'],
                   'ALPACA_KEY_ID':D['BROKER_KEY'],'ALPACA_SECRET_KEY':D['BROKER_SECRET_VAL'],
                   'ALPACA_BASE_URL':D.get('ALPACA_BASE_URL','https://paper-api.alpaca.markets'),
                   'ALTOGUARDA_PAPER_ACCOUNT_ID':D['BROKER_NUMBER']}},
    {'apiVersion':'v1','kind':'Secret','metadata':{'name':'altoguarda-worker-env'},
     'stringData':{
         'POSTGRES_PASSWORD':D['EXECUTOR_DB'],
         'ALPACA_KEY_ID':D['BROKER_KEY'],
         'ALPACA_SECRET_KEY':D['BROKER_SECRET_VAL'],
         'ALPACA_EXPECTED_ACCOUNT_NUMBER':D['BROKER_NUMBER'],
         'ALTOGUARDA_PAPER_ACCOUNT_ID':D['BROKER_NUMBER'],
         'ALT_AGI_API_TOKEN':D['AGENT_API_KEY'],
     }},
    {'apiVersion':'v1','kind':'Secret','metadata':{'name':'altoguarda-reader-env'},
     'stringData':{'POSTGRES_PASSWORD':D['READER_DB'],'AGENT_API_KEY':D['AGENT_API_KEY'],'ALT_AGI_API_TOKEN':D['AGENT_API_KEY'],'ALTOGUARDA_PAPER_ACCOUNT_ID':D['BROKER_NUMBER']}},
    {'apiVersion':'v1','kind':'Secret','metadata':{'name':'altoguarda-pgpassword-env'},
     'stringData':{'PGPASSWORD':D['DB_ADMIN']}},
    {'apiVersion':'v1','kind':'Secret','metadata':{'name':'altoguarda-agi-runtime-env'},
     'stringData':{'ALT_AGI_API_TOKEN':D['AGENT_API_KEY'],
                   'ALT_AGI_BACKEND_READ_TOKEN':D['AGENT_API_KEY'],
                   # alt-agi uses env_prefix="ALT_AGI_" — key must include prefix
                   'ALT_AGI_MARKETAUX_API_TOKEN':os.environ.get('MARKETAUX_TOKEN',''),
                   'ALT_AGI_SEC_EDGAR_USER_AGENT':os.environ.get('SEC_EDGAR_USER_AGENT','altagi/1.0 contact@altoguarda.com')}},
]
with open('/tmp/altoguarda_secrets.yaml','w') as f:
    yaml.dump_all(docs,f,default_flow_style=False,allow_unicode=True)
os.chmod('/tmp/altoguarda_secrets.yaml', 0o600)
print('secrets written to /tmp/altoguarda_secrets.yaml (outside repo, mode 0600) — 6 secrets')
PYEOF

podman kube play "/tmp/altoguarda_secrets.yaml"
info "Secrets applied"

# ── 4. alt-agi pod (no DB dependency — start first) ───────────────────────────
step "4. alt-agi pod"
sed "s|AGI_IMAGE_PLACEHOLDER|${AGI_IMAGE}|g" "$SCRIPT_DIR/agi.yaml" \
    > /tmp/altoguarda_agi.yaml
podman kube play --down /tmp/altoguarda_agi.yaml 2>/dev/null || true
podman kube play /tmp/altoguarda_agi.yaml \
    --configmap "$SCRIPT_DIR/agi-configmap.yaml" \
    --network intelligence-bridge
info "alt-agi pod started"
until curl -sf http://127.0.0.1:8090/health 2>/dev/null | grep -q "ok\|UP"; do
    printf "."; sleep 3
done; echo ""
info "✓ alt-agi healthy: $(curl -sf http://127.0.0.1:8090/health 2>/dev/null)"

# ── 5. PostgreSQL pod ──────────────────────────────────────────────────────────
step "5. PostgreSQL pod"
cp "$SCRIPT_DIR/db.yaml" /tmp/altoguarda_db.yaml
podman kube play --down /tmp/altoguarda_db.yaml 2>/dev/null || true
podman kube play /tmp/altoguarda_db.yaml \
    --configmap "$SCRIPT_DIR/configmap.yaml" \
    --network altoguarda-paper
info "PostgreSQL pod started"

info "Waiting for postgres readiness..."
until podman run --rm --network altoguarda-paper \
    -e PGPASSWORD="$DB_ADMIN" \
    docker.io/library/postgres:16-alpine \
    pg_isready -h db -U postgres -d observer -q 2>/dev/null; do
    printf "."; sleep 2
done; echo ""
info "PostgreSQL is ready"

# ── 6. Service pods ────────────────────────────────────────────────────────────
step "6. Service pods (api + orb-worker + alt-backend-reader)"
sed \
    -e "s|PAPER_IMAGE_PLACEHOLDER|${PAPER_IMAGE}|g" \
    -e "s|READER_IMAGE_PLACEHOLDER|${READER_IMAGE}|g" \
    "$SCRIPT_DIR/services.yaml" \
    > /tmp/altoguarda_services_applied.yaml
podman kube play --down /tmp/altoguarda_services_applied.yaml 2>/dev/null || true
podman kube play /tmp/altoguarda_services_applied.yaml \
    --configmap "$SCRIPT_DIR/configmap.yaml" \
    --network altoguarda-paper \
    --network intelligence-bridge
info "Service pods started"

# ── 7. Verification ────────────────────────────────────────────────────────────
step "7. Verification"
until podman ps --filter name=api-api --format '{{.Status}}' 2>/dev/null | grep -q "Up"; do sleep 3; done

echo ""
podman pod ls
echo ""
podman ps --format "table {{.Names}}\t{{.Status}}"

# Health checks
echo ""
for svc in "alt-agi:8090/health" "api:18849/api/v1/health" "reader:18851/health"; do
    name="${svc%%:*}"
    endpoint="${svc#*:}"
    r=$(curl -sf "http://127.0.0.1:$endpoint" 2>/dev/null || echo "unreachable")
    info "$name → $r"
done

# DB migration
MIG=$(podman run --rm --network altoguarda-paper \
    -e PGPASSWORD="$DB_ADMIN" docker.io/library/postgres:16-alpine \
    psql -h db -U postgres -d observer -XAt \
    -c "SELECT version_num FROM alembic_version" 2>/dev/null)
info "Migration: $MIG"
[[ "$MIG" == "0077_orb_liquidity_volume" ]] && info "✓ Schema current" || warn "Migration: $MIG"

echo ""
info "orb-worker log:"
podman logs --tail 5 orb-worker-orb-worker 2>/dev/null || warn "orb-worker logs not available yet"

echo ""
info "════════════════════════════════════════════"
info "Stack running (all images from GHCR):"
info "  Paper:  $PAPER_IMAGE"
info "  Reader: $READER_IMAGE"
info "  AGI:    $AGI_IMAGE"
info ""
info "Monitor: podman logs -f orb-worker-orb-worker"
info "Teardown: bash kube/apply.sh --down"
info "════════════════════════════════════════════"
