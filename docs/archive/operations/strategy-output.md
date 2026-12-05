# Strategy result for clients (AR-001, contract 0.12.0)

Call `GET /api/v1/trading/watchlist?accountId=...` with the owner's
authenticated assertion. The account's selected version determines the scan.
Use `strategyResult.outcome` for branching and `message` for display.

For the same list with order dispositions, read
`GET /api/v1/trading/accounts/{accountId}/order-review`. No ticker or signal
selection is required. `READY_TO_APPROVE` includes the exact funded ticket;
`BLOCKED`, `EXPIRED` and `CLOSED` include reasons and no approval payload.
This GET performs no reservations or broker calls. As with the watchlist,
`nextCursor` pages beyond 100 rows; pass `strategyResult.itemsScanId` as
`scanId` with the cursor to avoid mixing runs.

In 0.18.0, DAY research decisions carry `decisionStage`, `isCurrent`,
expiry, frozen `instrumentId`, and measurements. A price cross without
enough volume or quote confirmation is FORMING. A confirmed cross remains
visible during evaluation and after rejection/expiry. Routine no-cross rows
remain in the baseline. History and watchlist share their coverage, reason
codes and counts. Paused selections retain dated runs. Consult
`scheduledSelection` in the catalog before offering account activation.

Qualified SEC openings may use `entryApproval: OWNER_REVIEW` inside signed
account limits. `POST /trading/watchlist/{signalId}/tickets` with `accountId`,
`signalRevision` and `Idempotency-Key` consumes only a trusted account-bound
preflight. Return the original signal, native asset, bounded terms, maximum
cost including fees, expiry and canonical manifest. Funding reserves capacity;
only the later exclusive claim authorizes placement. The gateway path requires
the owner's `PAPER_SIGNATURE` on that exact manifest, in addition to the current
grant. Declining an unclaimed review cancels its active reservation; gross
grant charges are not replenished. No SEC version currently has a reviewed
release in this build. The DAY variants are research-only.

For SEC scans, `strategyResult.issuerCoverage` reports the filing date, source,
source batch ID, dated universe revision, and `expected` and `checked` issuer
lists (CIK and symbol). `null` means unknown. The lengths of the lists count
companies; `evaluated` counts filings. A failed attempt never borrows the
previous successful scan's issuer coverage. Historical mirror receipts use
their original immutable batch and universe, not today's selection.

* `MATCHES`: inspect `items`. Each strategy signal carries its `signalId`,
  symbol, stage, eligibility and reason codes. `evidence.conditions` contains
  the measured values, comparator and threshold; `evidence.citations` points
  back to the source. Treat `RESEARCH_ONLY` as a finding for display.
* `NO_MATCHES`: the successful scan returned zero signals over its coverage.
  A `PARTIAL` scan does not establish absence outside that coverage.
* `UNAVAILABLE`: the attempt failed. Counts are unknown. Any retained items
  are historical; `itemsScanId` and `itemsSession` identify their origin.
* `PAUSED`: the account selection is inactive. Rows are for historical display.

Use `(accountId, strategyVersion, itemsScanId, signalId)` to correlate a
finding across components. Follow `nextCursor` only while reading the same scan;
restart pagination if the scan ID changes. Counts describe the entire scan.
`source=AD_HOC` or `LEGACY` is not a scheduled decision. A SEC `instrumentId`
prefixed with `CIK:` identifies an issuer, not a broker asset. This response
does not authorize an order.

A selection with no first run returns `503 FIRST_SCHEDULED_SCAN_PENDING`;
an account without a selection or explicit ad-hoc scan returns
`409 SELECT_ACCOUNT_STRATEGY`. These are not empty successful scans.

### Scheduled issuer-event research (0.16.1)

Select `STRAT-003-ORB.iex-event-v1` with the existing account-strategy PUT,
without requested trading limits. Run `python -m app.strategy_agent_worker`
in the read-only paper deployment. Each regular-session minute is keyed by
installation, activation revision and UTC slot. `GET /strategy-runs/{runId}`
returns the frozen ORB comparison arm, public evidence packets and Hermes
receipts. The same signal IDs appear in the account watchlist after a valid
SUPPORTED result. An expired row is marked invalidated and cannot be a new
match. Read history without invoking Hermes again.

The worker uses the existing `hermes_client` HTTP API. Set `HERMES_API_URL`
(the Hermes `/v1` endpoint), `HERMES_MODEL`, and the Hermes bearer credential
on the worker. Set `STRATEGY_AGENT_ORIGIN` to the private FastAPI origin;
configure separate random `STRATEGY_SERVICE_KEY` and `STRATEGY_RESULT_KEY`
(at least 32 characters) on the API and worker. Callback credentials are never
sent to Hermes. The durable dispatch receiver at
`/api/v1/internal/hermes/strategy-evaluations` is the integration adapter;
Hermes itself needs no custom endpoint, SDK, model-provider key or plugin here.
Recovery retries the same unacknowledged dispatch, never an already claimed
model call. Unresolved inference expires under the original signal deadline.

### Native development (Python 3.12 and local PostgreSQL)

From `alt-backend`, install the project in a virtual environment and configure
a dedicated local `DATABASE_URL` using `postgresql+asyncpg`. For a selected
research account use `ENVIRONMENT=paper`, `TRADING_MODE=PAPER`, `BOT_MODE=DISABLED`,
an installation ID and owner subject, the service identities above, and a
desk assertion secret. The market worker also needs its Alpaca Paper read
configuration. Keep secrets outside the checkout. With that environment set:

```sh
alembic upgrade head
# Terminal 1
python -m uvicorn app.main:app --host 127.0.0.1 --port 18849
# Terminal 2, in the same environment
STRATEGY_AGENT_ORIGIN=http://127.0.0.1:18849 python -m app.strategy_agent_worker
```

For the reproducible local integration check, set `TEST_DATABASE_URL` to a
local `*_test` database whose role can create disposable databases, then run
`python -m pytest -q tests/surface/test_strategy_native.py tests/surface/test_strategy_agent.py`.
The native test uses a scripted HTTP response at the Hermes boundary and an
isolated candidate. It checks one inference across worker restarts and reads
the same accepted signal through both authenticated APIs. It requires no
market or model credentials.

### Why a confirmed breakout stopped (AR-001, contract 0.17.0)

`GET /strategy-runs/{runId}` includes the candidate symbol, reason codes and
`newsReview` on each evaluation. A successful search with no articles has
`returned: 0`; a provider failure has `returned: null`. When articles were
filtered, inspect the exclusion counts and the 24-hour cutoff. Historical
receipts with `newsReview: null` did not record these facts.
Hermes failure codes distinguish a transport timeout, an invalid response,
an out-of-packet citation, expiry while awaiting review and an actual verdict
received late. A failed or expired evaluation has no accepted finding.

For the local scheduled shadow installation, `STRATEGY_NATIVE_CONSUMER=true`
keeps inference delivery on the Mac beside the loopback Hermes API. The
scanner dispatches frozen packets as before. The native HTTP consumer claims
one still-current packet at a time, using its own short-lived assertion, and
receives a callback assertion limited to that run, account and signal.
It needs neither a broker key nor PostgreSQL access. A lost claim expires;
a restarted consumer cannot issue a second inference for the same claim.
`scripts/deploy_strategy_shadow.py` installs the native consumer LaunchAgent
using the Python interpreter that runs the script (use the backend venv).
Use `python -m app.native_strategy_consumer --once --profile
~/.local/share/alpharadar/hermes-strategy` for an individual delivery cycle.
