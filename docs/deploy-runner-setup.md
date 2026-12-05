# Self-Hosted Runner Setup — Deploy to Local Mac

This sets up a GitHub Actions self-hosted runner on your Mac so the
`deploy-local.yml` workflow can deploy the trading stack automatically
after each paper image build, or on-demand via the GitHub UI.

The runner connects **outbound** to GitHub — no inbound port or port
forwarding needed. Your Mac stays behind your home/office network.

---

## How it works

```
GitHub Actions CI
      │
      │  (1) paper image CI finishes → triggers deploy-local.yml
      ▼
GitHub Actions dispatcher
      │
      │  (2) dispatches job to your registered Mac runner via HTTPS
      ▼
Mac runner agent (background service)
      │
      │  (3) runs locally: podman pull → kube/apply.sh → health check
      ▼
Local podman stack (altoguarda-paper pod + intelligence-bridge)
```

---

## One-time setup

### Step 1 — Register the runner on GitHub

```bash
# 1. Go to: github.com/rrbanda/alt-backend → Settings → Actions → Runners
#    Click "New self-hosted runner" → macOS → ARM64
#    Copy the registration token shown on that page, then run:

mkdir -p ~/actions-runner && cd ~/actions-runner

# Download the runner (ARM64 macOS)
curl -o actions-runner-osx-arm64.tar.gz -L \
  https://github.com/actions/runner/releases/download/v2.321.0/actions-runner-osx-arm64-2.321.0.tar.gz
tar xzf actions-runner-osx-arm64.tar.gz

# Configure — paste token from GitHub UI when prompted
./config.sh \
  --url https://github.com/rrbanda/alt-backend \
  --token <PASTE_TOKEN_FROM_GITHUB_UI> \
  --name "altoguarda-mac" \
  --labels "self-hosted,macOS,arm64,altoguarda-mac" \
  --runnergroup "Default" \
  --work "_work"
```

### Step 2 — Install as a macOS launch service (runs at boot)

```bash
cd ~/actions-runner

# Install as a launchd service so it starts automatically
./svc.sh install
./svc.sh start

# Verify it's running
./svc.sh status
```

You should see `Active: active (running)`. The runner will now appear
as **Online** in GitHub → Settings → Actions → Runners.

### Step 3 — Add AGENT_API_KEY to GitHub Secrets

The deploy workflow uses `AGENT_API_KEY` to check if a trading session
is active before deploying.

```bash
# Get the value from your registered podman secret
podman secret inspect --showsecret alpharadar-strategy-shadow-hermes-api-key \
  --format '{{.SecretData}}' 2>/dev/null | tr -d '\n'
```

Go to: github.com/rrbanda/alt-backend → Settings → Secrets and variables
→ Actions → New repository secret

Name: `AGENT_API_KEY`, Value: paste the output above.

### Step 4 — Verify the runner can access podman

```bash
# Run as the same user the runner service runs as (usually your login user)
podman ps
podman secret ls | grep altoguarda
```

Both should work. If `podman` is not on PATH for the runner, add it:

```bash
echo 'export PATH="/opt/homebrew/bin:$PATH"' >> ~/actions-runner/.env
./svc.sh restart
```

---

## Using the deploy workflow

### Auto-deploy (recommended)

Every time the `Request qualified Paper image` CI workflow succeeds,
`deploy-local.yml` triggers automatically and deploys the new image.
Nothing to do — push to main, wait for CI, stack updates itself.

### Manual deploy

Go to: github.com/rrbanda/alt-backend → Actions → Deploy to local Mac
→ Run workflow

- **Paper image digest** (optional): paste a specific `sha256:...` to pin.
  Leave blank to auto-detect the latest signed image.
- **Confirm**: type `deploy` to confirm the deployment.

### Check deploy status

```bash
# See what the last deploy did
gh run list --workflow=deploy-local.yml --limit 5

# Stream a running deploy
gh run watch
```

---

## Safety design

| Risk | Mitigation |
|------|-----------|
| Deploy during active trading session | Workflow checks market hours + `/live/worker-status`; warns but does not block (session completes before stack restarts) |
| Wrong image deployed | Digest pinning — the paper image is always identified by immutable SHA256 digest |
| Runner has too much access | Runner only runs jobs from this specific repo; uses read-only GITHUB_TOKEN |
| Secrets leak | Runner never echoes secrets; AGENT_API_KEY scoped to health-check only |
| Runner offline at deploy time | Workflow queues for up to 24h; auto-deploy retries are not configured — deploy when runner comes back online |

---

## Stopping the runner

```bash
cd ~/actions-runner
./svc.sh stop      # stop the service
./svc.sh uninstall # remove from launchd (runner stays registered on GitHub)
```

To fully deregister:

```bash
./config.sh remove --token <REMOVAL_TOKEN_FROM_GITHUB>
```

---

## Troubleshooting

**Runner shows Offline on GitHub:**
```bash
cd ~/actions-runner && ./svc.sh status
# If stopped: ./svc.sh start
```

**podman: command not found during workflow:**
```bash
echo 'export PATH="/opt/homebrew/bin:$PATH"' >> ~/actions-runner/.env
cd ~/actions-runner && ./svc.sh restart
```

**kube/apply.sh fails — podman secrets missing:**
```bash
podman secret ls | grep altoguarda
# If missing, re-register secrets (see ops/DEPLOYMENT.md Prerequisites)
```

**Deploy blocked — wrong image SHA:**
```bash
# Get the latest signed image manually
gh api users/rrbanda/packages/container/alt-backend-paper/versions?per_page=1 \
  --jq '.[0].name'
# Then use Manual deploy with that digest
```
