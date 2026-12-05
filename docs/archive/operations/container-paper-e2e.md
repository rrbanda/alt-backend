# Run Altoguarda in containers

## 1. Start or resume the commissioned Paper desk

The API, PostgreSQL, archive feed, scan scheduler and ranked executor are
already Linux containers. On the installed Mac, keep the user session logged
in, the Mac awake and the Podman VM running. No app window or coding-agent
session is required. The #34 owner grant persists in the operating database;
startup, ordinary restart and qualifying ranked trades need no approval click.

From the backend checkout containing this runbook:

```sh
podman machine inspect --format '{{.State}}'
# If stopped: podman machine start
python3 -m scripts.paper_stack up
python3 -m scripts.paper_stack status
```

`up` checks the installed image IDs, resumes PostgreSQL, checks the schema and
epoch, resumes the API, feed and scanner, then wakes the existing supervisor.
Only that supervisor starts the ranked writer. Success reports HTTP liveness,
one active scanner, one matching grant and one executor lease. The command
can be repeated. `status` does not start services. If there is no matching
grant, check the account, image and pause/stop state. Never restore an old
grant or duplicate the desk in another database to resolve a startup failure.

## 2. Verify archive → scan receipt → next session's ranking

Use a completed session whose dated archive has published:

```sh
podman exec -i alpharadar-ranked-paper-worker python -B - 2026-11-25 \
  < scripts/container_scan_receipt.py
```

This reads the operating schema in a read-only transaction using the exact
ranked image. It loads the active authority, resolves the next session to
the receipt, re-ranks the archive and compares signal IDs, assets and order.
Output includes `scanId`, `entrySession`, `archiveSha256`, `coverage` and
`ranked`. `PARTIAL` means partial universe coverage; `ranked: []` means
no submission for that session. A late archive is recovered by the existing
locked strategy scheduler. Do not insert scan rows by hand.

## 3. Leave submission and recovery with the executor

At 09:45 ET the executor checks the fresh quote, account, risk and slot again.
It commits the durable single-use claim before dispatch. Following an
uncertain acknowledgment it looks up the existing client ID and executions;
do not retry a broker POST manually. Observe parent ID and status, filled
quantity, native stop/target, exit, cash and posted fees separately. See the
[operator guide](headless-standing.md) for the read projections and emergency
controls. Its historical AAPL commissioning commands are not startup steps.
Keep the operating DB, archive, incident spool and Podman secret bindings.
Never run `compose down -v` against the operating desk.

## 4. Start a clean installation for development or CI

This isolated Compose project starts a fresh DB, runs migrations, then
starts the API and scan scheduler. It binds HTTP to loopback and has no
broker keys, operating volumes, standing grant or order-writing executor.
It requires Docker Compose with service completion and health dependencies.
From the backend checkout in one shell:

```sh
export BOOTSTRAP_DB_PASSWORD="$(openssl rand -hex 24)"
docker compose -f compose.bootstrap.yaml build api
docker compose -f compose.bootstrap.yaml up -d --wait db api scanner
curl -fsS http://127.0.0.1:18859/api/v1/health
docker compose -f compose.bootstrap.yaml ps -a
docker compose -f compose.bootstrap.yaml down
```

On Podman use `podman compose` in place of `docker compose`. Keep the same
private password if reusing that project's volume. AR-004/BT1/BT3: building
or starting a container must never create execution authority. The current
no-click broker-writing path applies to the existing commissioned desk and
approved image, not a new host, changed image or empty database.
