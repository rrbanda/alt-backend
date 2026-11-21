# AR-001/002/007: persistent paper strategy activation

The authenticated owner selects one version for a taxable account. The worker runs
independently of API replicas and browser sessions. PEAD scans the latest NYSE session
15 minutes after its regular close (including early closes). The filed-EPS strategy
uses the latest session whose filing day has ended, at 00:15 New York time. These
are daily-input strategies; polling more often does not create hourly signals.
The first activation checks the most recent available scheduled slot. After downtime
only the latest due session is evaluated, with no retroactive order placement.

**Run:** install dependencies, apply migration `0014`, configure the installation,
owner and PAPER mode. Run `python -m app.strategy_worker` alongside FastAPI, or
`docker compose --profile strategies up -d strategy-worker`. For a bounded operational
check `python -m app.strategy_worker --once` drains due work. `STRATEGY_POLL_SECONDS`
sets polling latency. PostgreSQL locks and unique session slots prevent duplicate
commits for competing workers. SEC downloads take place outside DB transactions.

**SEC intake (migration 0021):** the original and Basic scanners read only a
committed `sec_batches` row in their installation/mode/session. Each normalized
daily export (at most 16 MiB) is retained with exact bytes, SHA-256, source
revision, receipt time, row count and accession/registrant index. The batch and
all index rows commit together. Repeat delivery of identical bytes/source is
idempotent; conflicting revisions require explicit operator review. A published
empty batch is an observation over that source's coverage. A missing batch is
`SEC_FILING_BATCH_MISSING`; neither implies the whole market had no filings.

In the migration/operator DB principal, `python -m app.sec_ingest batch YYYY-MM-DD
--source PROVIDER:REVISION` accepts the `sec_yoy.Export` JSON stream on stdin.
Existing authorized exports may be piped once; editing a mounted file does not
alter any scan. Register dated `membership.Universe` data on stdin using
`python -m app.sec_ingest universe YYYY-MM-DD`. This is a trusted operator or
ingestion-service interface, not an owner/browser upload permission.

For unattended collection, register an authorized dated universe. The local
read-only observer selects `SEC_FILING_SOURCE=NASDAQ_MIRROR`: it reads Nasdaq's
filing index and QuoteMedia's filed inline-XBRL, with no email or SEC requests.
An empty scoped batch means the mirror listed no original 10-Q for the covered
issuers and day. Index gaps, inconsistent issuer/period metadata, or document
errors prevent publication. Research results cite the SEC accession and compare
consolidated quarterly diluted EPS in USD/share. The separate `EDGAR` provider
requires the scanner's fair-access contact (`SEC_USER_AGENT`). A DB lease fences
competing downloads and permits takeover after a 30-minute expiry. Source
failure never publishes an empty success. Intake is limited to the selected
historical membership and the SEC extractor's coverage. No automatic revision
replacement, bulk historical catch-up or market-wide completeness is asserted.
The separate PEAD strategy still uses `PEAD_SCAN_ARCHIVE`.

Monitoring: `python -m app.sec_feed_health` prints a redacted JSON status for
the latest due session; exit 2 means no usable batch. `batchRows: null` is
missing, while `batchRows: 0` is a published empty batch. Configure an external
monitor to route this status. Source contact and universe coverage are reported
against the *due filing day*, not simply the latest registered revision.

Local recovery drill: `python -m scripts.check_observer_restore` exports a
repeatable-read snapshot from the local observer, dumps it, restores it to
a temporary no-network Postgres, and compares every public table's count and
ordered row digest. Only after a match does it retain the private backup and
redacted receipt. This tests local logical recovery, not PITR or off-site storage.

**Desk API:** `GET /strategies` discovers versions. `PUT /trading/accounts/{account_id}/strategy`
sets `strategyVersion`, `enabled`, `expectedRevision` (zero on first activation) and
optional `requestedLimits`. Use the same intent key on retry. Get the same resource
for activation and recent run receipts. `/trading/watchlist?accountId=...` is scoped
to the selection. Without an activation, supply `scanId` to inspect an ad-hoc
research result explicitly. Pause invalidates a previous signature; status still
shows historical runs.

**Bounded automatic paper policy:** limits on per-order dollars, total dollars,
exposure, count and expiry are bound to owner, installation, account, strategy
version, order profile and revision. Sign exactly the returned `canonicalGrant`
bytes using the private Ed25519 key outside the app. `STRATEGY_GRANT_PUBLIC_KEY`
enrolls only the public key; use `/strategy/grant` to record the hex signature.
Editing or pausing clears the grant. Today the strategy registry has no
paper-eligible strategy; this worker records a blocked decision for every match.

Recurring authority is separate from the independent $100 conformance ticket.
For a qualified version, one signed, unexpired grant can fund multiple distinct
filings up to its count, cash and exposure limits. The opening underwriter
validates the funded account's reconciled positions before publishing capacity.
Paper position weights do not block buys or cap their size.
`QUALIFICATION_REQUIRED` does not authorize a broker send. An automatic order
worker still needs a qualified signal/preflight producer and compatible Alpaca
order procedure. Migration `0015` adds an immutable grant-charge ledger. The
internal `reserve_and_authorize` handoff narrows strategy-sized units by per-order,
cumulative, order-count and exposure caps under the account lock. A charge,
reservation, exact ticket, exclusive gateway claim, audit event and intent
commit in the caller's transaction. Unknown legacy gross exposure blocks issuance.
Dispatch rechecks the activation signature, expiry and current revision before
claiming the attempt. This handoff is tested in the isolated execution profile;
the scheduled scanner does not turn research-only matches into eligible signals.
The separate paper-probe order API is not used.

Verified by `tests/surface/test_curl_desk.py` (HTTP activation and independent CLI
worker restart on a fresh DB), and `tests/surface/test_strategy_activation.py`
(exchange holidays, early close, concurrent claims, new/continuing matches,
signature verification, missing file recovery, account scope and pause).

Contract 0.7.0 adds optional `requestedLimits.protectionPolicy`. When the owner
selects `POST_FILL_GTC_V1`, the signed review explicitly covers the gap between
the buy fill and confirmation of its stop. A credential-free curl test exercises
this exact grant through FastAPI, including restart of the independent scanner.
Migration 0016 and `app.postfill_worker` implement the candidate managed-entry
path. `POSTFILL_PAPER_ENABLED` defaults false. A backend test uses the migrated
ledger and simulated broker observations for the 3+17 fill and lost-ACK cases.
Neither result is broker qualification.

The monitor derives session 20 from the first corroborated buy fill and the NYSE
calendar, including early closes. It records a critical review/overdue incident
if units remain; it cannot cancel stops or execute a timed sale under this grant.
On unknown execution history or a conflicting correction the monitor freezes
new entries. Leave the deployment disabled until independent strategy, funding,
exit authority, operator recovery and native order conformance evidence exist.

Migration 0018 adds immutable exit send claims. For an opted-in timed grant
the worker looks up each previously attempted cancellation, reconciles native
fills and remaining inventory, and can claim one market-on-close order per entry.
An accepted DELETE is not proof that the stop is canceled. An ambiguous POST
is recovered by its client ID only. No qualified release is installed by default.
`PAPER_CLS_RELEASE_FILE` is a small local JSON envelope `terms, signature`;
the independent E04 reviewer signs RFC 8785 canonical `terms` with Ed25519
(`PAPER_CLS_REVIEW_PUBLIC_KEY`, hex). Required terms: profile
`ALPACA_PAPER_US_EQUITY_CLS_V1`, scope, native account, asset ID, symbol,
evidenceRef, and timezone-aware sessionClose, start and cutoff. The cutoff is
specific to the session, including early closes. Remove the release to stop
new timed actions; the owner grant is checked independently. Store neither
account-bound release files nor signing keys in the repository.

**Opening handoff (0019, contract 0.9.0).** The scan records a durable decision
per SEC event and activation run. Research-only matches remain blocked. A
qualified match with current timed-exit terms can queue for the first minute
of its next NYSE session (a conservative execution window). The worker drains
ready opening jobs before scans and never carries a missed buy to another day.
An internal underwriting producer must publish the fresh risk/signal references
and verified quote with `opening_jobs.publish_preflight`; no public command
accepts these inputs. `opening_quote.read_opening` reads a dated primary
opening print and fresh SIP quote for a mapped native asset. A missing or
unauthorized feed or funding proof blocks; historical Basic coverage is not
a real-time SIP entitlement. The chosen funding source is an account-bound
broker record explicitly evidencing settled cash, reconciled forward with
complete subsequent activity. No such production source has yet been enrolled.
The funding transaction reserves capacity, consumes the event and commits
`TICKET_AUTHORIZED` plus the ticket ID. Only the separate gateway sends it.

`python -m scripts.paper_funding_history` checks the existing account's activity
history in the read-only paper profile. It saves the native activity export with
owner-only permissions under `~/.local/share/alpharadar/alpaca-paper/funding/inbox`
and a redacted receipt under `~/.local/share/alpharadar/funding-observations`.
A cash journal can reconcile booked cash without proving its original settlement;
that export is not automatically a settled funding baseline.

For a missing baseline, request from Alpaca an account-bound, dated paper record
confirming settled USD and any unsettled items, or documented settlement semantics
for the identified journal plus subsequent activities. Separately verify latest SIP
entitlement: successful historical SIP queries do not prove real-time access.
During an eligible opening assessment an observed permission denial is persisted
as `REALTIME_SIP_PERMISSION_REQUIRED` in the account decision history.

### Container topology (AR-002/003/004, BT1, E01/E08)

Use `docker-compose.yml` with `compose.paper-strategy.yml` and the
`paper-strategy` profile for a dedicated paper installation. Inspect the merged
config privately: it contains resolved credentials. The one-shot `paper-migrate`
service upgrades the installation's Postgres database before workers start.
The scanner can expire overdue opening jobs; only the gateway consumes
non-expired underwriting into tickets. The API has its write switches disabled.
The gateway is off by default and has no public ports. Its auction release is
a read-only mount (`WORKER_REVIEWS_DIR`, `closing-auction.json`).

The gateway reconciles existing managed orders before new exposure, handles
at most one new send attempt per cycle, and persists a scoped freeze/alert on
unexpected reconciliation failure. A queued entry expiring without a dispatch
claim becomes `EXPIRED` in its receipt, retains its reservation for review and
does not cause any broker request. An ambiguous send remains a lookup case.

`pytest -q tests/tickets/test_funded_issuer.py -k gateway_cycle` exercises one
funded opening fixture from recorded filing through managed entry, loss of the
acknowledgment, GTC stop, session-20 stop cancellation, a racing partial sell,
auction sale of the remaining units and a closed receipt. Broker I/O, underwriting
and session timing are test fixtures. This is not strategy or native broker
qualification. The settlement/buying-power record and real-time SIP permissions
are still outstanding on the enrolled account.

### Automatic accounting-source handoff (AR-001/002/004)

The overlay also runs `python -m app.underwriting_worker` in broker-read mode.
An enrolled accounting/underwriting service publishes `<opening-job-id>.json`
by atomic rename into `WORKER_OPENING_EVIDENCE_DIR` (read-only to the worker).
The owner does not sign these per-event source documents. The envelope contains
`terms` and the hex Ed25519 `signature` over RFC 8785 canonical terms. The
separate public key `OPENING_EVIDENCE_PUBLIC_KEY` is pinned at deployment;
neither the owner nor closing-auction key may substitute for it.

`app.services.opening_underwriter.Evidence.model_json_schema()` gives the input
schema. Emit decimal amounts as decimal strings and times with UTC offsets.
Each packet binds the owner, installation, account and native account, event,
activation revision and owner grant digest, dated asset mapping, policy and
approved entry prices, mandate, fresh household book references, conservative
fee bound, and the scoped settled-cash baseline and movements. It lasts at most
60 seconds. The provider is responsible for attesting that the coverage and
settlement records are trustworthy. A signed assertion is not broker proof.

Only a queued, independently qualified filing with a matching funded signal
is eligible. After reading the latest SIP data, the worker rechecks scope,
expiry and source signature under the job lock. It reconstructs risk capacity
from the reviewed inputs and existing full book snapshots. Publishing that
snapshot and the immutable opening preflight is one DB transaction. The
gateway still validates the owner grant and consumes the event. Missing packets
expire via the existing opening slot; invalid packets are blocked. There is
no source signer, release packet or production publisher enrolled by default.

### Basic forward observation (AR-001/002/004/006)

Migration `0020` and the `basic-observer` service in the paper-strategy Compose
overlay support `STRAT-002-SEC-EPS-YOY.basic-iex-v1`. `BASIC_OBSERVER_ENABLED=true`
enables reads for a selected, active strategy on a bound paper account. The
scan transaction creates one observation slot per filing in the first regular
session after filing day. The slot starts at open +17 minutes and expires at
+18 minutes. A missed slot is recorded, never moved to the next session.
Each result is immutable and available in the run's decision reason codes.
The first IEX quote must still be fresh after retrieving the delayed primary
print; polling or fetching a large cohort may yield unavailable observations.

The funded path requires a matching Basic-version signal, independently signed
accounting packet, current verified books and bounded grant for this version.
It consumes the exact stored passing observation, including asset, exchange,
limit, stop, quote time and source digest. Research-only observations cannot
authorize tickets. The paper grant endpoint remains disabled for this profile
until actual account funding and strategy qualification are reviewed. No
existing reference-version signature authorizes a Basic ticket.

Development check: `python -m scripts.sec_basic_costed` reads the pinned Basic
pilot and existing locally cached SIP execution tape. Displayed IEX quotes
decide entry; subsequent SIP quotes model fills after latency. July 5, 2022
EBF: 24 simulated units at $19.80 plus $1 entry fee. The quote freshness limit
was exceeded with the position open. Do not report a closing fill or net result.
