#!/usr/bin/env bash
# Export registered podman secrets to files for use with compose.paper.yaml.
# Run once to populate $SECRET_DIR from the existing registered secrets.
#
# Usage:
#   mkdir -p /path/to/secrets && chmod 700 /path/to/secrets
#   bash ops/scripts/export_secrets.sh /path/to/secrets
#
# This copies the existing registered secrets (from the original deployment)
# into plain files that podman-compose 1.6.x can mount via {file: ...}.

set -euo pipefail

DIR="${1:?Usage: export_secrets.sh <SECRET_DIR>}"
mkdir -p "$DIR"
chmod 700 "$DIR"

echo "Exporting registered secrets to $DIR ..."

_export() {
    local registered="$1"
    local filename="$2"
    podman run --rm \
        --secret "${registered},target=/run/secrets/s" \
        alpine:latest \
        cat /run/secrets/s > "${DIR}/${filename}"
    chmod 600 "${DIR}/${filename}"
    echo "  ✓ ${filename}"
}

# Alpaca broker credentials
_export "alpharadar-basic-observe-alpaca-key-id"               broker_key
_export "alpharadar-basic-observe-alpaca-secret-key"            broker_secret
_export "alpharadar-basic-observe-alpaca-expected-account-number" broker_number

# Database credentials
_export "alpharadar-basic-observe-postgres-password"            db_admin
_export "alt-paper-executor-db"                                  executor_db
_export "alt-paper-reader-db"                                    read_db

echo ""
echo "Done. Secrets written to $DIR:"
ls -la "$DIR"
echo ""
echo "Now run:"
echo "  SECRET_DIR=$DIR podman-compose -f compose.paper.yaml up -d"
