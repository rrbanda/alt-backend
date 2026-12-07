#!/usr/bin/env bash
# Ensure the Podman machine is running and its tunnel is healthy.
# Called by teardown.yml and deploy.yml as the first step.
set -euo pipefail

# Fast path: already up and tunnel is live
if podman info >/dev/null 2>&1; then
  echo "Podman machine already running"
  exit 0
fi

# Try starting (no-op if already running)
podman machine start 2>&1 || true

# Wait up to 10s for tunnel to come up
for i in 1 2 3 4 5; do
  if podman info >/dev/null 2>&1; then
    echo "Podman machine started successfully"
    exit 0
  fi
  sleep 2
done

# Machine is running but tunnel is stale — stop+start resets SSH forwarding port
echo "Tunnel stale — cycling machine to reset SSH forwarding"
podman machine stop 2>&1 || true
podman machine start 2>&1

# Wait up to 60s for tunnel after cycle
for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
  if podman info >/dev/null 2>&1; then
    echo "Podman machine ready after cycle"
    exit 0
  fi
  sleep 3
done

echo "ERROR: Podman machine not reachable after stop+start"
exit 1
