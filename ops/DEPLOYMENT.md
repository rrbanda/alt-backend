# ALT-ORB-01 Deployment

This is the authoritative deployment reference. There is **one** deploy path:
`ansible/deploy.yml`, run by an operator against an image that CI has already
built and published to GHCR. CI never deploys.

---

## How a release goes out

```
push to main ──► CI: tests                                    (every push)
date > .github/paper-release-request; push
            ──► CI: "Request qualified Paper image"            builds, tests in the
                                                               image, signs, publishes
                                                               ghcr.io/rrbanda/alt-backend-paper@sha256:…
operator    ──► ansible-playbook ansible/deploy.yml -e paper_image=…@sha256:…
```

1. Merge to `main` and confirm CI is green.
2. Request a paper image (or `gh workflow run "Isolated Paper release signer" --ref main`):
   ```bash
   date > .github/paper-release-request
   git add .github/paper-release-request && git commit -m "ci: request paper release" && git push
   ```
3. When "Request qualified Paper image" has succeeded (~10 min), read the digest:
   ```bash
   gh api 'users/rrbanda/packages/container/alt-backend-paper/versions?per_page=1' --jq '.[0].name'
   ```
4. Deploy it (outside 07:30–16:15 ET, after the worker logs `orb_session_complete`):
   ```bash
   ansible-playbook -i ansible/inventory.ini ansible/deploy.yml \
     --vault-password-file ~/.altoguarda-vault-pass \
     -e paper_image=ghcr.io/rrbanda/alt-backend-paper@sha256:<digest> \
     -e agi_image=ghcr.io/rrbanda/alt-agi@sha256:<digest>
   ```
   Before a real run, `--check` shows the plan without changing anything.

---

## What `deploy.yml` guarantees

- **Idempotent.** It converges the stack. Re-running with the same inputs reports
  `changed=0` and restarts nothing. A pod group is recreated only when its rendered
  manifest, configmap or secrets changed, or it is not running. A db restart also
  recreates the service pods.
- **Fails before it changes anything.** These run first: the market-hours guard
  (`scripts/deploy_window_guard.py`), pinned-digest checks for the paper and alt-agi
  images, the vault token checks, the image pulls, and the alt-agi volume permission
  check. Any failure leaves the running stack untouched.
- **Pinned images.** `paper_image` and `agi_image` must be `…@sha256:<digest>` (a
  `localhost/…` image is also accepted for agi). At the end it asserts the pods run
  exactly those images.
- **One source of credentials.** All credentials come from the encrypted vault
  `ansible/vault/secrets.yml` (AES256). Podman secrets are written from it with
  data comparison, so unchanged values are not rewritten. Pod secrets are rendered in
  memory, never written to disk.
- **Data is never removed.** `altoguarda-paper-data` (PostgreSQL) and `alt-agi-data`
  (DuckDB) are kept. Housekeeping removes only dangling anonymous (64-hex) volumes,
  never other volumes on the host.

| Option | Effect |
|---|---|
| `-e reader_image=…@sha256:…` | Pin the reader (default `alt-backend-reader:latest`) |
| `-e force_market_hours=true` | Deploy inside 07:30–16:15 ET. **Restarts orb-worker mid-session.** |
| `-e force_recreate=true` | Recreate every pod even if nothing changed |
| `--check` | Show the plan; change nothing |

Stop the stack: `ansible-playbook -i ansible/inventory.ini ansible/down.yml`. This
removes the pods and keeps the data volumes, images and secrets; `deploy.yml` brings
the stack back as it was.

---

## What runs

Five pods are started with `podman kube play` from `kube/*.yaml`:

| Pod | Image | Port |
|---|---|---|
| `db` | `postgres:16-alpine` (volume `altoguarda-paper-data`) | internal 5432 |
| `api` | paper image, `CMD api`; init container `setup-db` runs migrations and DB roles | 18849 |
| `orb-worker` | paper image, `CMD orb-worker` | — |
| `alt-backend-reader` | `alt-backend-reader` | 18851 |
| `alt-agi` | alt-agi image (volume `alt-agi-data`) | 8090 |

Networks: `altoguarda-paper` (db, api, worker, reader) and `intelligence-bridge`
(to alt-agi). Rendered manifests live in `~/.altoguarda/deploy/` (mode 0700); they
are how the play detects changes.

Live execution is permanently disabled: `ALTOGUARDA_LIVE_EXECUTION_ENABLED=true`
raises `ValueError` at config load.

---

## One-time host setup

On macOS: install Podman (`podman machine init && podman machine start`),
`ansible` with the `containers.podman` collection (`ansible-galaxy collection
install containers.podman`), and `gh`. Then place the vault password in
`~/.altoguarda-vault-pass` (mode 0600). The playbook creates the networks, podman
secrets and volumes itself.

**Another host (prod):** add it to `ansible/inventory.ini` with
`ansible_connection=ssh` and run the same playbook. Nothing in it is specific to
this Mac apart from the inventory entry.

Vault contents and rotation: see `ansible/vault/README.md`.

---

## Verifying a deployment

The play already checks health, the running images and the schema, and prints a
summary. For deeper functional checks run
`ansible-playbook -i ansible/inventory.ini ansible/test.yml --vault-password-file ~/.altoguarda-vault-pass`.

```bash
podman ps --format '{{.Names}} {{.Image}} {{.Status}}'
podman logs --tail 20 orb-worker-orb-worker      # orb_worker_start … mode=PAPER, alpaca_connected
curl -s http://127.0.0.1:18849/api/v1/health
curl -s http://127.0.0.1:8090/health
```

---

## Images

| Image | Built by | Used by |
|---|---|---|
| `ghcr.io/rrbanda/alt-backend-paper` | `paper-release-signer.yml` (multi-arch, tested inside the image, signed + attested) | api, orb-worker |
| `ghcr.io/rrbanda/alt-backend-reader` | `build-reader.yml` (every push to main) | alt-backend-reader |
| `ghcr.io/rrbanda/alt-agi` | alt-agi repo CI | alt-agi |

The compose files (`compose.paper.yaml`, `compose.dev.yaml`, `compose.reader.yaml`)
are for local development only. They are not a deploy path.
