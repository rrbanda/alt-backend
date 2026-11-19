# WP08 — release and operations

**Status:** HOLD. Depends on WP01. A household-only drill also depends on WP03. A gateway drill also depends on WP06. Neither drill is a V1 completion by itself.

**Requirements:** AR-000 isolation and recovery. Working-product architecture restore rules. Acceptance BT6 restore half. Evidence E08 is the claim this packet prepares and does not close.

**Depends on:** WP01. WP03 or WP06 for the capability under test.

**Owner:** operator.

**Broker write:** none while writers are disabled. After recovery, writers stay disabled until provider activity since the backup has been reconciled. This packet's tests use the fake adapter from WP06 when that packet exists. They do not place live capital.

## Deliverable

Repeatable drills and measurements. No production claim.

- Restore onto a copy with writes disabled. Rebuild projections from immutable events. Compare balances, approvals, intents, and receipt counts with the backup manifest.
- Inject a provider fill that happened after the backup. The reconciler records it before any writer is enabled. A restored stale dispatch row is not sent.
- A rollback does not resurrect a consumed authorization.
- Independent monitor heartbeat is a separate process from the API in the test harness. Research fixtures stopping does not stop that heartbeat (architecture manifest).
- Record quote age, approval-to-ack time, oldest unresolved intent, unprotected duration, import age, and job lag as fields that can be unknown. Do not fill them with fabricated uptime.
- A narrow green liveness result cannot reopen the gate.
- Paper and live settings cannot point at the same database in the default compose file. Compose for local development may start API, PostgreSQL, and Redis. It does not include live credentials.

## Permitted paths

`tests/ops/**`, `scripts/restore-drill*` if they only call the test database, `docs/wp1/ops-measurements.md` created by this packet for the measured fields, and compose overrides that contain no secrets.

Forbidden: production deploy, DNS changes, real credentials, and enabling writers inside the drill before the post-backup reconcile assertion.

## Principals

Operator may run the drill and acknowledge an incident. Operator cannot sign or reopen the gate. Reopening remains a separate authenticated action with incident-specific evidence (be-settings).

## Negative tests

1. BT6: start two API processes, one leased job window, one recorded outcome.
2. Restore, then present a post-backup fill. Dispatch count does not increase. The fill is appended once.
3. Consumed approval stays consumed after rollback of a later transaction.
4. Liveness returning success does not set the gate open.
5. API process killed during a research fixture: the heartbeat fixture still fires, and no order is sent.
6. Holiday and early-close calendar fixtures do not schedule a session that the exchange calendar marks closed. The calendar is `America/New_York`.
7. Paper and live database URLs in the sample config are different. A config that sets them equal fails closed.

## Expected output

`tests/ops` exits 0 on fixtures. The PR records commands and exit status. It marks E08 as not run. Measured production numbers stay blank until an operator runs them on the deployed environment.

## Blocked evidence

E08. E01 still required for the build that is deployed. Q4 before any enterprise topology. Limited live trading needs a separate human authorization and is not a consequence of this PR.

## Out of scope

Customer traffic, on-call rotation approval, and profitability claims.
