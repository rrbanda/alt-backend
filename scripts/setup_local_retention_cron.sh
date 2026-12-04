#!/bin/bash
# Set up weekly local data retention using cron (for local development on macOS/Linux)
# Runs every Monday at 5:00 AM — mirrors the Kubernetes CronJob timing
#
# Usage: bash scripts/setup_local_retention_cron.sh

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RETENTION_SCRIPT="$SCRIPT_DIR/run_retention.sh"

# Check if cron entry already exists
if crontab -l 2>/dev/null | grep -q "orb_retention"; then
    echo "Local retention cron already installed:"
    crontab -l | grep orb_retention
    exit 0
fi

# Add weekly Monday 5 AM cron entry
(crontab -l 2>/dev/null; echo "0 5 * * 1 bash $RETENTION_SCRIPT >> /tmp/orb_retention.log 2>&1  # orb_retention") | crontab -
echo "Installed local retention cron job:"
crontab -l | grep orb_retention
echo ""
echo "Logs at: /tmp/orb_retention.log"
echo "To remove: crontab -e and delete the orb_retention line"
