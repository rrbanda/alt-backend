# Trading backend: dependency order and acceptance

AR-001/002/003/004/006; ADR-0001/0002, DEC-05/08/15/17/21. A real order is accepted
only under its actual channel and execution environment. Apply migration `0008`.

| Order | Work and current status | Acceptance |
|---|---|---|
| 1 | Strategy identity and market inputs. Reference registry and bounded read-only archive intake implemented; vendor rights, universe/session integrity and original EPS vintages still need E02 qualification. | Discover the ID/version via `/strategies`. No archive is `503`, incomplete observations are partial, genuine zero matches are possible. |
| 2 | Historical eligibility. Development trial registration, isolated Nautilus worker, report and execution trace implemented. Multi-event portfolio simulation, trial comparison, walk-forward, locked holdout and independent DEC-15 review remain. | Register a content digest, reproduce development fills and costs; a single completed trial cannot become `PAPER_ELIGIBLE`. |
| 3 | Discovery. Session scan, paginated run history, scoped watchlist and inline five-condition evidence implemented. | The setup evaluator is shared with the replay engine. Retries preserve the scan ID; corrected archive bytes produce distinct evidence. |
| 4 | Actionable preflight. Reference sizing exists; production issuance still needs a qualified strategy, approved regime and exposure policy, reconciled settled cash, independent current quote and durable capacity reservations. | Fresh next-session T1/T2/T3, blocked stale/over-cap and cross-account cases. Research match yields `409`, never an executable ticket. |
| 5 | Placement. Existing exclusive manual/gateway claims and durable dispatch exercised in the isolated test profile. Enable real manual instructions only after step 4; broker submission additionally requires E04/E06 and an enrolled human grant. | Exact account, digest, signer, expiry, limit and stop terms; one claim wins. If the supported order form cannot satisfy the two lifetimes, keep it unsupported. |
| 6 | Observations. Existing Alpaca paper account/orders/positions/fill reads; scoped receipt now uses the bound account and matched native order, with nullable unconfirmed fills. Full stream/reconnect ingestion, corrections, fees and independent protective coverage remain. | Unknown acceptance retains capacity; no resubmit. External orders must not acquire a strategy ticket merely by symbol. |
| 7 | Exit and settlement. Development simulation exercises entry, stop and closed-trade P&L. Real exits need Q1/Q5 ownership/stop arbitration, durable closeout and reconciled settlement. | A partial stop reduces the eligible exit size; no duplicate sale, and a missed cutoff never implies a fill. |
| 8 | Deployment and proof. Schedule archive ingestion and research workers, rehearse loss of ACK/restart, run credentialed paper conformance. Live is a separately qualified IBKR capability. | Persist the E02–E06 evidence records and operator sign-off per capability; no broker write as part of CI. |

## Running the research path

Set `PEAD_SCAN_ARCHIVE` to a read-only directory containing `YYYY-MM-DD.json`.
The JSON shape is `Batch` in `app/services/session_scan.py`: a session date,
source reference, evidence class, coverage flag and an array of market events.
Each event supplies comparable EPS vintages, release time, eligible-instrument flag,
historical capitalization, and aligned completed regular-session instrument/SPY bars.
The runner evaluates five setup conditions on each event at its observation time.
An operator export is an input, not a qualification or endorsement. Test-fixture
exports are rejected outside a test deployment. `POST /trading/scans` evaluates a
bounded batch before responding and records the result atomically with its intent key.

For development backtests install `.[research]` in the worker. Mount the same read-only
`PEAD_RESEARCH_ARCHIVE` in the API and worker. A development dataset is
`{ "packet": …, "ticks": […] }` per `app/research/trial_worker.py`, stored as
`<sha256 of exact file bytes>.json`. The request binds that digest, the frozen
PEAD policy digest (`policyDigest` in the reference replay), a unique trial name and
`window: DEVELOPMENT`. Run `python -m app.research.trial_worker` per queued job with
the same DB, scope and mode and without broker credentials. Poll `/backtests/{id}`,
then `/research-reports/{evidenceId}`; `/backtests/{id}/trace` exposes the private
simulated fills and ending ledger. Do not count it in forward-paper performance.

## Verify through HTTP

With the local `TEST_DATABASE_URL` described in `desk-curl.md`:

```sh
python -m pip install -e '.[dev,research]'
python -m pytest -q tests/surface/test_curl_desk.py tests/research/test_session_scans.py tests/tickets
```

The curl journey starts at a freshly migrated database, reads catalog/scan/signal IDs,
inspects evidence, attempts ticket preparation and checks the specific qualification
block. The separate development path starts a worker process, reads the returned
report and trace, and checks the independently calculated −268.50 USD sample ledger.
Neither the scan nor the simulation proves a broker order occurred.

## Registered multi-event studies (migration 0009)

An operator in a fresh isolated study scope runs `python -m app.research.register_study manifest.json`
before any trial in that scope. The manifest binds `studyId`, `sourceEvidenceRef`, `strategyVersion`,
`parameterDigest` and `windows`, each with `phase`, inclusive NY `start`/`end` and
`datasetDigest`. Register development first, one or more subsequent validation windows, then
one disjoint final holdout. Each file contains `{"samples":[{"packet":...,"ticks":[...]}]}`.
Submit normal backtest commands using `trialRegistryId` equal to `studyId:1`, `studyId:2`, etc.,
and the corresponding registered phase in `window`. Retrieve window results through the existing
report endpoint. The development single-event trace endpoint has no cohort response shape.

The reference cohort runner uses one account and one occupied slot, orders simultaneous
candidates by surprise then instrument, carries realized P&L within each window, and
checks decision and outcome dates. Windows reset to the same input-book model; there is
no training/optimization or production promotion. Below-minimum samples withhold aggregate
return metrics. A worker commits `RUNNING` before opening the dataset for evaluation; a crash
requires operator investigation rather than a second look at a holdout. Database restrictions
apply inside the study scope and do not prove an operator has never seen a vendor file elsewhere.

Free earnings actuals sample: `examples/data/sec-edgar-aapl-eps-2024q2.json` contains one
public filed diluted-EPS fact. It lacks analyst consensus and is not a scan archive.

## STRAT-002-SEC-EPS-YOY.reference-v1 (AR-001/006)

This separate discovery hypothesis compares current and year-ago quarterly GAAP
diluted EPS from the same original 10-Q, using USD/share. Skip ambiguous contexts,
Q4, amendments and YTD values. For a filing with only a date, the data becomes
available at midnight NY time after the filing day. The CIK identifies the issuer;
this is not yet a broker instrument binding. The baseline has no approved exit or sizing policy.

Set `SEC_YOY_ARCHIVE` to an operator-mounted directory. For a first check use the supplied
`examples/data/sec-yoy`, request a strategy scan for `2025-05-02`, and inspect the
watchlist and evidence as above. Source: [Apple Q2 FY2025 statement](https://www.sec.gov/Archives/edgar/data/320193/000032019325000057/R2.htm).
To prepare another research input from an SEC XBRL Company Concept download use
`python -m app.research.sec_yoy CONCEPT.json SYMBOL ACCESSION REPORT_END` and store its
output as `YYYY-MM-DD.json` by filing date. Check SEC fair-access requirements when downloading.

SEC event-study backtests use the existing trial registration, worker and report API:
use the SEC strategy ID/version, `digest(EVENT_POLICY)` from `app.research.sec_yoy`
(digest function in `app.research.decisions`), and exact dataset-file digest.
The `Dataset` schema in `app/research/sec_study.py` requires the accession-bound filings,
exchange calendar and dated issuer/benchmark prices with source references. Measure from
the first regular open after filing day to the 20th close relative to SPY. Gaps in the
eligible cohort suppress the headline metric. No order ledger is produced by an event study.
Real read-only check: `python -m examples.sec_yoy_market_probe` returned
−0.060579686397592321 excess price return over May 5–June 2, 2025 for the one Apple example
using historical IEX daily prices. No dividend adjustment, costs, cross-sectional
coverage or strategy eligibility claim follows from that check.

## Paper execution disposition (AR-002/003)

Retain the DAY limit entry plus GTC protective stop requirement. A GTC entry cancelled
by a scheduler changes the failure semantics and is not approved. Alpaca's documented
single OTO TIF cannot encode both lifetimes. Capabilities and ticket rejection expose
this limitation. For order observations with a missing ACK, look up the precommitted
client order ID, then fetch its native order with nested legs under verified account
identity. A failed lookup does not authorize retry or release capacity.

## Capacity issuer and multi-issuer evidence (AR-002/004/006, BT3)

Migration `0010` adds nullable, account-bound settled-cash and heat observations and a fee
commitment per reservation. Null means unknown, including existing legacy rows. The internal
`funded_issuer.issue` locks the gate then the funded account and rechecks the signal, quote,
book, mandate, risk snapshot, active household commitments and fee reserve. It inserts a
frozen ticket, leg, reservation and audit record in one caller-owned transaction. The internal
test profile exercises this under contention and rollback; it does not supply verified
production funding evidence or activate `prepareTicket` for a research-only scanner signal.

Read-only selected-issuer SEC study (2025 spring filings): AAPL, MSFT, GOOGL and AMZN,
four eligible EPS comparisons, average 20-session IEX price return relative to SPY
`-0.002245417693269911` (fraction), no simulated orders. Input digest
`bc894f878d43471e7c4f953307d32d89bc447cdd9100372e8b4ffe3dcc891f08`.
To reproduce with an authorized Paper read environment:

```sh
python -m examples.sec_yoy_market_probe examples/data/sec-yoy/2025-05-02.json examples/data/sec-study/issuers-2025q1.json
```

This selected sample is not a locked holdout, a costed account-level return, or a passing
strategy qualification. Entry/size/exit policy for STRAT-002 remains unapproved. The
existing DAY/GTC requirement and no automatic retry rule remain binding on all adapters.
