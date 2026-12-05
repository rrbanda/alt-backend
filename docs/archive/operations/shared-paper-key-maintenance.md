# AR-004 / AR-002: retiring the shared Paper credential (BT1, BT3)

**Decision:** qualify revocation of the shared credential. No maintenance or
order authorization is implied. This procedure is for the existing single
authoritative ledger. The current portable executor still blocks dispatch.

## Blast radius and replacement distribution

The six running containers were identified by their Podman secret references
(key ID **and** secret), not by printing their environments. Also observed:
38 nonrunning containers with the key-ID reference. Re-enumerate immediately
before a window. Inspect launchers, on-demand control/diagnostic containers,
scheduled jobs, secret stores, keep-alive connections and websocket sessions.
Reference enumeration is a lower bound; it cannot establish nobody made a copy.
Provider revocation, not deleting the Podman secret, invalidates copies.

| Existing consumer | Impact of revocation | Target access after qualification |
|---|---|---|
| `alt-paper-0046-reader` | Brokerage read API goes stale | No raw key. Authenticated read projections only; fail unavailable on stale data. |
| `alpharadar-standing-paper-worker` | Legacy validation/recovery can no longer contact Alpaca | Retire with no replacement key. Unresolved legacy ownership or a recovery claim is a **no-go**. |
| `alpharadar-strategy-shadow-worker` | Currently carries the key unnecessarily for the close scan | No broker access. Reads the dated archive; writes the locked scan receipt. |
| `alpharadar-strategy-shadow-momentum-feed` | SIP capture, asset and related data reads can fail | Approved market-data reads only. Verify actual SIP entitlement and a dated archive; no new order-capable key mount. |
| `alpharadar-strategy-shadow-api` | Fresh broker-backed views can fail | No raw key. Serve only verified read projections or explicit unavailability. |
| `alpharadar-ranked-paper-worker` (#34) | Entry, order lookup, monitoring and reconciliation lose access | Retire with no replacement key. Only the separately approved successor can dispatch. |

Independent risk collector: authorized fresh account/positions/orders/activity
reads only; no order-capable secret. Scan scheduler, DB, UI, supervisor,
artifact builder and model get no broker secret. The time-limited retirement
witness is separately trusted: it needs both credential pairs, uses fixed
HTTPS GET `/v2/account` only and must exit and relinquish secret mounts
before the writer starts.

### Provider capability gate

[Paper Trading](https://docs.alpaca.markets/us/docs/paper-trading) and
[Market Data](https://docs.alpaca.markets/us/docs/getting-started-with-alpaca-market-data)
document Paper credentials and dashboard regeneration. Do **not** assume two
concurrent usable keys, a grace period, a key-creation API, or preservation
of the key ID. Treat any ordinary Trading API key pair as order-capable.
[BrokerDash fine-grained access controls](https://docs.alpaca.markets/us/docs/credential-management)
are documented for **Broker API**, not proof of scoped keys for this desk.
[Trading API OAuth](https://docs.alpaca.markets/us/docs/using-oauth2-and-trading-api)
documents `env=paper`, default read access, optional `data` and separate
`trading`/`account:write` scopes. This is a different authentication flow.
Do not assume an enrolled app, a valid token, or SIP access here.

Proposed default: successor writer alone holds the steady-state raw trading
pair. Nonwriters needing provider reads must use a **qualified read path**:
a Paper-only app token with evidenced scopes and no write scope, or an
independently qualified typed read service with independently enforced route,
method and secret isolation. A second holder of an unrestricted pair requires
specific owner review and is not covered by this default. A local “read-only”
flag is not a broker permission. Verify exact account, required data feeds,
actual holdings/order/fill reads, observer freshness, TLS and entitlement
before scheduling retirement. If no such path is available, **do not rotate**.
Do not test scope by placing/canceling an order. Verify provider configuration,
scope evidence and network/secret placement; exercise negative verbs in fixtures.
Never mint a token implicitly authorizing live access.

## Window and decision records

Select a closed exchange session with an operator present and enough time to
recover before the next required observation, capture, or entry. Review the
actual holiday/early-close calendar; do not promise an outage duration until
a timed rehearsal exists. Two distinct signed/authenticated decisions:

* **A — retirement only:** named deployment/account/cluster, retiring image,
  secret generation and before-witness hash, UTC time bounds, exact consumers
  and downtime, secret custody, stop conditions, recovery owner. A fresh
  `GET /v2/account` before rotation must bind the actual original pair.
  The rehearsal evidence cannot substitute for the fresh window packet.
* **B — trading authority:** final runnable config and platform-manifest
  digest (not a repack/doctor placeholder), account, strategy, risk terms,
  epoch, cluster and approved successor workload identity. Activation must be
  gated on completed A and fresh reconciliation. Neither decision authorizes
  a discretionary test order.

Record each stage with a durable timestamp and immutable evidence reference.
Persist intent **before** any irreversible change; after an ambiguous result
read back the actual state. Never retry regeneration because the UI timed out.
No secret values or authorization headers in receipts, logs, PRs or tickets.

1. **Pre-window no-go checks.** Verify the final image and deployment graph,
   restore a current backup in isolation, verify epoch, incident set,
   completed risk minutes, unchanged limits, exact active grant and one lease.
   Reconcile actual account, orders, executions, fees, positions and all
   reservations including the existing unknown AAPL hold. Halt for any new
   unknown, open parent, partial fill, strategy exposure requiring monitoring,
   missing protection or ambiguous submit. An existing reservation is neither
   a new fill nor available risk. Confirm the scanner archive is durable.
2. **After decision A only:** inhibit both launch agents, restart policies,
   legacy runners and operator start paths. Quiesce fresh claims using the
   approved pause procedure; preserve all receipts. Record final broker and
   journal high-water marks. Close all old workers/streams and check their
   termination by immutable IDs. Drain in-flight I/O. Require zero writers
   and zero leases; a pending action must be reconciled, never replayed.
3. **Database fence.** Temporarily deny executor login; drain established
   executor sessions, verify zero backend PIDs and locks. Check ordered HBA
   rules including Unix socket and both loopbacks. No `trust` path for the
   retiring principal may remain reachable. Rotate DB material; verify the
   old login is refused on every permitted route. No candidate may write yet.
4. **Broker fence.** Using the owner's actual Paper dashboard or other
   independently verified provider-supported procedure, regenerate/revoke
   the identified pair. Store new material only in the approved secret store,
   under a new secret version. Assume old and new do not overlap. Run the
   isolated witness under the real maintenance approval: verify prior receipt
   hash, account and secret commitment, then **new 200 / old 401 / new 200**
   on the same TLS-verified Paper account endpoint within ten seconds and
   inside the approved window. A wrong ID, typo, timeout, redirect, 403,
   429, 5xx or ambiguous dashboard state cannot prove revocation. A REST 401
   does not itself prove already-authenticated websocket sessions closed.
   Record the proof and dispose of witness access; never distribute the pair
   to the six old workloads. Ensure no previously mounted credential or stale
   broker session lets a retired container continue using broker access.
5. **Restore reads first.** Start the designated readers only. Verify the
   rendered AND running secret/mount/network inventory against exact approved
   workload IDs, not service names alone. Verify SIP entitlement, fresh
   reconciled observer records, dated archive/receipt agreement and protected
   reservations. If the market is closed, an observer heartbeat is not a
   new session minute; gate the next eligible entry on actual required history.
   Reconcile any movements during downtime from broker orders, executions and
   cash. Keep entries disabled on discrepancy.
6. **Only after B and every preceding check:** bind the final digest to its new
   grant, start the successor on the authoritative ledger, verify precisely
   one lease and one authorized writer. Test old login rejection without an
   order. Verify supervision, restart recovery and pause persistence. Record
   actual provider order/child IDs and reconciled cash only if a legitimate
   authorized opportunity subsequently occurs.

## Failure and recovery

* **Before retirement:** abort with the incumbent intact. If already paused,
  do not silently undo the pause. Verify current grant before any resumption.
* **Paused or stopped, revocation unconfirmed:** keep entries disabled.
  Reconcile claims, source processes, DB sessions and broker auth before
  proceeding. A credential observed working before the window is not proof
  that it still works now.
* **Old credential revoked, successor not ready:** accept the expected outage.
  Recover forward using the new secret, with reads only until reconciled.
  A break-glass read capability must have been qualified in advance. Do
  not reissue the new key to all old containers or restart an old writer.
* **After any possible successor submit:** freeze entries, resolve native
  order IDs, fills, protection and costs by the original claim. An unknown
  acknowledgement precludes rollback until independently resolved.
* **Reverse handoff:** separate approval; stop and independently fence the
  successor at both DB and broker, drain sessions, reconcile again, then
  issue fresh restricted credentials and verify valid image-bound authority
  for the rollback binary. Keep the latest authoritative DB and all claims.
  Neither an old backup, old grant nor retired key is a rollback mechanism.

**Portable read implementation:** `broker-boundary` holds the credential and
uses the existing authenticated GET adapter. Private Unix sockets on distinct
named volumes expose only fixed capture, risk-minute, and existing API read
operations to their respective consumers. No consumer supplies an arbitrary
broker URL, HTTP method, headers, credentials or order request. Capture and
observation were exercised from credential-free, network-none containers on
real Paper account and SIP data; the after-hours observation is **not** a
regular-session risk-minute receipt. API view authorization still uses the
existing service-key records. Restore those private verifier records to the
`reader-scopes` volume for production parity.

**Release gate:** production dispatch must belong to the same credential
boundary without exposing an order RPC to these consumers. The standalone
portable executor still refuses dispatch. Verify market-hours observation
continuity, exact final executable, durable fence consumption and recovery
before asking for retirement or release approval.
