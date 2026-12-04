#!/bin/bash
# Manual ORB data retention — archive sessions older than N days.
# Wraps orb_archive_old_sessions() from migration 0074.
#
# Usage:
#   bash scripts/run_retention.sh          # default: 90 days
#   bash scripts/run_retention.sh 30       # archive sessions older than 30 days
#
# The function deletes commands → positions → sessions in FK order
# using DELETE ... RETURNING (no long table locks). Safe to run during low-traffic.

set -euo pipefail

DAYS=${1:-90}

echo "=== ORB Data Retention ==="
echo "Archiving sessions older than ${DAYS} days..."
echo ""

podman exec db-db psql -U postgres -d alt_backend -c \
  "SELECT archived_sessions, archived_positions, archived_commands
   FROM orb_archive_old_sessions(${DAYS});"

echo ""
echo "Current DB state after retention:"
podman exec db-db psql -U postgres -d alt_backend -c \
  "SELECT * FROM orb_retention_summary;"

echo ""
echo "Done."
