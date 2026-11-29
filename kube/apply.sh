#!/usr/bin/env bash
# ALT-ORB-01 paper trading stack — podman kube play deployment
# Usage: bash kube/apply.sh [--down]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
IMAGE_TAG="${PAPER_IMAGE:-localhost/alt-backend-paper:local}"

GREEN='\033[0;32m'; YELLOW='\033[1;33m'; RED='\033[0;31m'; NC='\033[0m'
info()  { echo -e "${GREEN}[apply]${NC} $*"; }
warn()  { echo -e "${YELLOW}[warn]${NC}  $*"; }
die()   { echo -e "${RED}[fail]${NC}  $*" >&2; exit 1; }
step()  { echo -e "\n${GREEN}══ $* ══${NC}"; }

# ── Teardown ───────────────────────────────────────────────────────────────────
if [[ "${1:-}" == "--down" ]]; then
    info "Tearing down altoguarda paper stack..."
    for name in services_applied db; do
        [[ -f "/tmp/altoguarda_${name}.yaml" ]] && \
            podman kube play --down "/tmp/altoguarda_${name}.yaml" 2>/dev/null || true
    done
    # Also try by pod name in case temp files are gone
    for pod in api orb-worker alt-backend-reader db; do
        podman pod rm -f "$pod" 2>/dev/null || true
    done
    # Remove kube-managed secrets
    for s in altoguarda-db-env altoguarda-api-env altoguarda-worker-env altoguarda-reader-env altoguarda-pgpassword-env; do
        podman secret rm "$s" 2>/dev/null || true
    done
    info "Stack stopped. Data volume preserved."
    info "To destroy DB data: podman volume rm altoguarda-paper-data"
    exit 0
fi

# ── 1. Build paper image if not present ───────────────────────────────────────
step "1. Paper image"
if podman image exists "$IMAGE_TAG" 2>/dev/null; then
    info "Image already present: $IMAGE_TAG"
else
    info "Building paper image (this takes ~2 minutes)..."
    cd "$REPO_ROOT"
    podman build -f Containerfile.paper -t "$IMAGE_TAG" . || die "Image build failed"
    info "Image built: $IMAGE_TAG"
fi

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

# AGENT_API_KEY — try known names, fall back to env var
AGENT_API_KEY=""
for cand in "alpharadar-strategy-shadow-hermes-api-key" "alt-agi-api-token" "agent-api-key"; do
    val=$(podman secret inspect --showsecret "$cand" --format '{{.SecretData}}' 2>/dev/null | tr -d '\n' || true)
    if [[ -n "$val" ]]; then AGENT_API_KEY="$val"; info "agent_api_key from: $cand"; break; fi
done
if [[ -z "$AGENT_API_KEY" ]]; then
    AGENT_API_KEY="${AGENT_API_KEY_VALUE:-placeholder-set-agent-api-key}"
    warn "AGENT_API_KEY not found in podman secrets — using placeholder. Set AGENT_API_KEY_VALUE or run:"
    warn "  podman secret create alt-agi-api-token <(echo -n 'your-token')"
fi

# Remove old kube-managed secrets before recreating
for s in altoguarda-db-env altoguarda-api-env altoguarda-worker-env altoguarda-reader-env altoguarda-pgpassword-env; do
    podman secret rm "$s" 2>/dev/null || true
done

info "Writing kube/secrets.yaml (secrets keyed by env var name for envFrom injection)..."
export DB_ADMIN EXECUTOR_DB READER_DB BROKER_KEY BROKER_SECRET_VAL BROKER_NUMBER AGENT_API_KEY
python3 - <<'PYEOF'
import yaml, os
D=os.environ
docs = [
    {'apiVersion':'v1','kind':'Secret','metadata':{'name':'altoguarda-db-env'},
     'stringData':{
         'POSTGRES_PASSWORD':D['DB_ADMIN'],
         'ALPHARADAR_BASIC_OBSERVE_POSTGRES_PASSWORD':D['DB_ADMIN'],
         'ALT_PAPER_EXECUTOR_DB':D['EXECUTOR_DB'],
         'ALT_PAPER_READER_DB':D['READER_DB'],
     }},
    {'apiVersion':'v1','kind':'Secret','metadata':{'name':'altoguarda-api-env'},
     'stringData':{'POSTGRES_PASSWORD':D['READER_DB'],'AGENT_API_KEY':D['AGENT_API_KEY'],'ALT_AGI_API_TOKEN':D['AGENT_API_KEY']}},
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
]
with open(os.environ['SCRIPT_DIR']+'/secrets.yaml','w') as f:
    yaml.dump_all(docs,f,default_flow_style=False,allow_unicode=True)
print('kube/secrets.yaml written')
PYEOF
export SCRIPT_DIR
python3 - <<'PYEOF'
import yaml, os
D=os.environ
docs = [
    {'apiVersion':'v1','kind':'Secret','metadata':{'name':'altoguarda-db-env'},
     'stringData':{
         'POSTGRES_PASSWORD':D['DB_ADMIN'],
         'ALPHARADAR_BASIC_OBSERVE_POSTGRES_PASSWORD':D['DB_ADMIN'],
         'ALT_PAPER_EXECUTOR_DB':D['EXECUTOR_DB'],
         'ALT_PAPER_READER_DB':D['READER_DB'],
     }},
    {'apiVersion':'v1','kind':'Secret','metadata':{'name':'altoguarda-api-env'},
     'stringData':{'POSTGRES_PASSWORD':D['READER_DB'],'AGENT_API_KEY':D['AGENT_API_KEY'],'ALT_AGI_API_TOKEN':D['AGENT_API_KEY']}},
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
]
with open(os.environ['SCRIPT_DIR']+'/secrets.yaml','w') as f:
    yaml.dump_all(docs,f,default_flow_style=False,allow_unicode=True)
print('kube/secrets.yaml written')
PYEOF

podman kube play "$SCRIPT_DIR/secrets.yaml"
info "Secrets applied"

# ── 4. Postgres pod ────────────────────────────────────────────────────────────
step "4. PostgreSQL pod"
cp "$SCRIPT_DIR/db.yaml" /tmp/altoguarda_db.yaml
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
done
echo ""
info "PostgreSQL is ready"

# ── 5. Service pods ────────────────────────────────────────────────────────────
step "5. Service pods (api + orb-worker + reader)"
sed "s|PAPER_IMAGE_PLACEHOLDER|${IMAGE_TAG}|g" "$SCRIPT_DIR/services.yaml" \
    > /tmp/altoguarda_services_applied.yaml

podman kube play /tmp/altoguarda_services_applied.yaml \
    --configmap "$SCRIPT_DIR/configmap.yaml" \
    --network altoguarda-paper \
    --network intelligence-bridge
info "Service pods started"

# ── 6. Verification ────────────────────────────────────────────────────────────
step "6. Verification"
info "Waiting for services to initialize..."
until podman ps --filter name=api-api --format '{{.Status}}' 2>/dev/null | grep -q "Up"; do sleep 3; done

echo ""
podman pod ls
echo ""
podman ps --format "table {{.Names}}\t{{.Status}}"

# Health checks
echo ""
info "API health (127.0.0.1:18849):"
for i in $(seq 1 15); do
    r=$(curl -sf http://127.0.0.1:18849/api/v1/health 2>/dev/null || true)
    [[ "$r" == *"UP"* ]] && { info "✓ $r"; break; }
    printf "."; sleep 2
done; echo ""

info "Reader health (127.0.0.1:18851):"
for i in $(seq 1 15); do
    r=$(curl -sf http://127.0.0.1:18851/health 2>/dev/null || true)
    [[ -n "$r" ]] && { info "✓ $r"; break; }
    printf "."; sleep 2
done; echo ""

# DB migration
MIG=$(podman run --rm --network altoguarda-paper \
    -e PGPASSWORD="$DB_ADMIN" docker.io/library/postgres:16-alpine \
    psql -h db -U postgres -d observer -XAt \
    -c "SELECT version_num FROM alembic_version" 2>/dev/null)
info "Migration: $MIG"
[[ "$MIG" == "0068_intelligence_gate" ]] && info "✓ Schema current" || warn "Unexpected migration: $MIG"

# orb-worker logs
echo ""
info "orb-worker startup log:"
podman logs --tail 10 orb-worker-orb-worker 2>/dev/null || warn "Could not fetch orb-worker logs yet"

echo ""
info "════════════════════════════════════════════"
info "Stack running:"
info "  API:    http://127.0.0.1:18849/api/v1/health"
info "  Reader: http://127.0.0.1:18851/health"
info ""
info "Monitor: podman logs -f orb-worker-orb-worker"
info "Teardown: bash kube/apply.sh --down"
info "════════════════════════════════════════════"
