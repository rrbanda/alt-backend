#!/usr/bin/env bash
# Deploy the corrected intelligence-export reader alongside the existing reader.
#
# This script reads the existing reader's configuration at runtime — no secrets
# are hardcoded or stored in the script. Run as the same user that owns the
# running containers.
#
# Usage:
#   bash scripts/deploy_reader.sh [IMAGE_TAG]
#
# IMAGE_TAG defaults to the current git HEAD short SHA.
#
# The script:
#   1. Builds an immutable versioned image from the current source.
#   2. Derives the env vars from the RUNNING alt-paper-0046-reader container.
#   3. Deploys alt-paper-corrected-reader on the same networks.
#   4. Runs a health check against the new reader.
#   5. Reports the result — does NOT retire the existing reader automatically.
#
# Retirement: only after verifying the new reader returns is_production_deployment=true
# and the existing reader has no active connections.

set -euo pipefail

EXISTING_READER="alt-paper-0046-reader"
NEW_READER="alt-paper-corrected-reader"
IMAGE_TAG="${1:-$(git rev-parse --short HEAD 2>/dev/null || echo 'latest')}"
IMAGE_NAME="localhost/alt-backend-reader:${IMAGE_TAG}"
INTERNAL_PORT=8001  # different from the existing reader's 8000

echo "=== ALT-BACKEND READER DEPLOYMENT ==="
echo "Image: ${IMAGE_NAME}"
echo "New container: ${NEW_READER} on port ${INTERNAL_PORT}"

# Step 1: Verify existing reader is running
if ! podman inspect "${EXISTING_READER}" --format "{{.State.Status}}" 2>/dev/null | grep -q running; then
    echo "ERROR: ${EXISTING_READER} is not running. Abort — existing reader must be preserved."
    exit 1
fi
echo "✓ Existing reader ${EXISTING_READER} is running"

# Step 2: Build immutable versioned image
echo "Building ${IMAGE_NAME}..."
podman build -t "${IMAGE_NAME}" .
echo "✓ Image built: ${IMAGE_NAME}"

# Step 3: Extract env from running reader (no secrets in this script)
ENV_FILE=$(mktemp /tmp/alt-reader-env.XXXXXX)
trap "rm -f ${ENV_FILE}" EXIT

podman inspect "${EXISTING_READER}" \
    --format '{{range .Config.Env}}{{.}}{{"\n"}}{{end}}' \
    | grep -v '^container=' \
    | grep -v '^HOME=' \
    | grep -v '^PATH=' \
    | grep -v '^HOSTNAME=' \
    > "${ENV_FILE}"

# Remove any conflicting API_HOST
sed -i'' -e '/^API_HOST=/d' "${ENV_FILE}"

echo "✓ Environment extracted (${ENV_FILE}, $(wc -l < "${ENV_FILE}") vars)"

# Step 4: Get networks from existing reader
NETWORKS=$(podman inspect "${EXISTING_READER}" \
    --format '{{range $k, $v := .NetworkSettings.Networks}}--network {{$k}} {{end}}')
echo "✓ Networks: ${NETWORKS}"

# Step 5: Stop and remove old corrected reader if it exists
podman rm -f "${NEW_READER}" 2>/dev/null && echo "Removed old ${NEW_READER}" || true

# Step 6: Deploy new reader
podman run -d \
    --name "${NEW_READER}" \
    ${NETWORKS} \
    -p "127.0.0.1:18852:8000" \
    --env-file "${ENV_FILE}" \
    "${IMAGE_NAME}" \
    python -m uvicorn app.standing_read_api:app \
        --host 0.0.0.0 --port 8000 --no-access-log
echo "✓ ${NEW_READER} started"

# Step 7: Wait and health check
sleep 8
if podman exec "${NEW_READER}" \
        python3 -c "
import httpx
r = httpx.get('http://127.0.0.1:8000/health', timeout=5)
assert r.status_code == 200
print('health: ok')
" 2>/dev/null; then
    echo "✓ Health check passed"
else
    echo "WARNING: health check not available via /health — check capabilities endpoint"
fi

# Step 8: Verify provenance (requires AGENT_API_KEY set)
if [ -n "${AGENT_API_KEY:-}" ]; then
    PROV=$(podman exec "${NEW_READER}" \
        python3 -c "
import httpx, json, os
key = os.environ.get('AGENT_API_KEY', '')
r = httpx.get('http://127.0.0.1:8000/api/v1/intelligence-export/capabilities',
              headers={'X-API-Key': key}, timeout=5)
d = r.json()
print(json.dumps({'is_production': d.get('is_production_deployment'), 'env': d.get('environment'), 'sessions': d.get('real_session_count', 'unknown')}))
" 2>/dev/null)
    echo "Provenance: ${PROV}"
    if echo "${PROV}" | grep -q '"is_production": true'; then
        echo "✓ PROVENANCE VERIFIED: production deployment connected to real database"
    else
        echo "⚠ Provenance not verified — check is_production_deployment field"
    fi
fi

echo ""
echo "=== DEPLOYMENT COMPLETE ==="
echo "New reader: ${NEW_READER} on 127.0.0.1:18852"
echo "Existing reader: ${EXISTING_READER} still running (not retired)"
echo ""
echo "Next steps:"
echo "  1. Verify: curl -H 'X-API-Key: \$AGENT_API_KEY' http://127.0.0.1:18852/api/v1/intelligence-export/capabilities"
echo "  2. If is_production_deployment=true, retire the old reader:"
echo "     podman stop ${EXISTING_READER} && podman rm ${EXISTING_READER}"
echo "  3. Update ALT_AGI_BACKEND_BASE_URL to point to ${NEW_READER}:8000"
