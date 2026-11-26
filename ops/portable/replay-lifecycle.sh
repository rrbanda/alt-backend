#!/bin/sh
# AR-004/BT1/BT3: disconnected historical restoration and adapter verification.
# Requires local images only. The DB service is new, temporary and has no network.
set -eu
umask 077
: "${REPLAY_DUMP:?private pre-cutover Nov 25 09:11 fixture backup}"
: "${REPLAY_ARCHIVE:?private restored archive dir containing Nov 24 and Nov 25}"
: "${PAPER_IMAGE:?local qualification artifact}"
cd "$(dirname "$0")/../.."
root=$PWD
r=$(podman run --pull=never --rm -d --network none --tmpfs /var/lib/postgresql/data:rw,size=256m \
    -e POSTGRES_HOST_AUTH_METHOD=trust postgres:16-alpine)
trap 'podman rm -f "$r" >/dev/null' EXIT
test "$(podman inspect "$r" --format '{{.HostConfig.NetworkMode}}')" = none
podman exec "$r" sh -ec 'for n in $(seq 1 20); do pg_isready -qh 127.0.0.1 && exit 0; sleep 1; done; exit 1'
podman exec "$r" psql -Xq -v ON_ERROR_STOP=1 -U postgres postgres -c \
  'create role observer login; create role alt_paper_control login noinherit; create role alt_paper_executor login noinherit; create role alt_paper_reader login noinherit; create role alt_paper_receipts login noinherit'
podman exec "$r" createdb -U postgres -O observer scenario
podman exec -i "$r" pg_restore -U postgres -d scenario --exit-on-error < "$REPLAY_DUMP"
podman exec -i "$r" psql -Xq1 -U observer -v ON_ERROR_STOP=1 scenario < ops/portable/fence.sql
query() { podman exec "$r" psql -XAtq -v ON_ERROR_STOP=1 -U observer scenario -c "$1"; }
n=$(query "select native from pilot_risk_epochs")
d=$(query "select desk from pilot_risk_epochs")
old=$(query "select policy->>'releaseImage' from standing_grants where disabled_at is null and policy ? 'legacyCommissioning'")
img=$(podman image inspect "$PAPER_IMAGE" --format '{{.Id}}')
id="sha256:${img#sha256:}"
run() {
  podman run --pull=never --rm --network "container:$r" --entrypoint python \
    -e TRADING_MODE=PAPER -e ENVIRONMENT=paper -e INSTALLATION_ID=local-strategy-shadow \
    -e OWNER_SUBJECT=local-shadow-owner -e MOMENTUM_STANDING_PAPER=True \
    -e "MOMENTUM_VALIDATION_ACCOUNT_ID=$n" -e ALPACA_EXPECTED_ACCOUNT_NUMBER=fixture \
    -e ALPACA_KEY_ID= -e ALPACA_SECRET_KEY= -e ALT_MOM_SCAN_ARCHIVE=/archive \
    -v "$REPLAY_ARCHIVE:/archive:ro" -v "$root/tests:/app/tests:ro" "$@"
}
ctl=DATABASE_URL=postgresql+asyncpg://alt_paper_control@127.0.0.1/scenario
run -e "$ctl" -e "PAPER_EXECUTOR_IMAGE=$old" "$PAPER_IMAGE" -Bm scripts.paper_admin pause-entries --desk "$d" --uid 501 --json >/dev/null
run -e "$ctl" -e "PAPER_EXECUTOR_IMAGE=$id" -e COEXIST_SCENARIO=1 "$PAPER_IMAGE" -Bm tests.tickets.forward_clone_activate
run -e DATABASE_URL=postgresql+asyncpg://observer@127.0.0.1/scenario "$PAPER_IMAGE" -Bm app.strategy_worker --once
run -e DATABASE_URL=postgresql+asyncpg://alt_paper_executor@127.0.0.1/scenario \
    -e BOT_MODE=PAPER -e PAPER_RANKED_PILOT_WORKER=True -e MOMENTUM_VALIDATION_WORKER=True \
    -e "PAPER_EXECUTOR_IMAGE=$id" -e PORTABLE_REHEARSAL=1 -e PORTABLE_FENCE_REHEARSAL=1 "$PAPER_IMAGE" -Bm tests.tickets.forward_clone_sessions
test "$(query 'select count(*) from momentum_writes')" = 1
