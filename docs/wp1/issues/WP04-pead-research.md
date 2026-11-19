# WP04 — PEAD source and research, offline

**Status:** HOLD for any platform runner. Oracle fixtures may be specified before WP01 because they perform no broker write and do not need the API. Assigning `PAPER_ELIGIBLE` stays blocked.

**Requirements:** AR-001, AR-006 (DRAFT). Strategy spec STRAT-001-PEAD. Acceptance S1–S4. P1–P7 are required for a full lifecycle replay and are not claimed by the component tests alone.

**Depends on:** rights and a sample for any real series (E02). WP01 only for the platform runner. Q2 before a strategy freeze.

**Owner:** quant and data.

**Broker write:** none. The research module has no broker credentials and no import of the gateway package.

## Deliverable

Pure functions and versioned fixtures.

- S1: prior surprises −0.10, 0, 0, +0.10. Sample variance 0.02/3. Actual 1.20 versus pre-announcement consensus 1.00. SUE about 2.44949. With the oracle's bars, all five conditions pass. Result is an eligible signal for the next session, not an order.
- S2: consensus first available after the announcement is ineligible. Actual equal to the original consensus is ineligible. Zero variance, fewer than four prior observations, mismatched EPS basis, or incomplete confirmation bars return a reason and no invented value. An event at 09:30 ET or on a holiday uses DEC-21's next regular session.
- S3: gap above the maximum permitted price, or an expired quote, yields no executable ticket. A holdout used to pick parameters contaminates promotion. Broker paper without a passing research gate is connectivity evidence only.
- S4: gross +3.00, commission 2.00, slippage 2.00, spread 1.00, net −2.00. If fills already include spread and slippage, pre-commission fill P&L is 0.00 and net is still −2.00. Net R is −0.10 when authorized risk is 20.00. The gate reads the net.
- Same strategy version, dataset hash, and date range produce the same output. A new run appends a new report. It does not overwrite the prior report.
- Missing point-in-time consensus marks the event ineligible with `DATA_UNAVAILABLE`.
- Status text from a model is ignored. Thresholds in CONFIG decide status, and only after AR-006 is approved and E03 exists.

## Permitted paths

`app/research/**`, `tests/research/**`, `fixtures/pead/**`. The package must not import `app.brokers` or HTTP broker clients.

Platform persistence of the report waits on WP01 and uses that packet's migration rules. A standalone test module may run without the database.

## Principals

Researcher principal is read-only over frozen inputs. It cannot edit thresholds or sign.

## Negative tests

1. S1–S4 expected numbers. Shuffle input rows only after the comparator is explicit. Otherwise keep the oracle order.
2. A post-announcement revision of consensus flips S1 to ineligible.
3. Positive gross and negative net does not pass.
4. Model JSON that says `PAPER_ELIGIBLE` leaves status unchanged.
5. Importing the research package does not open a socket and does not read `ALPACA_*` or `IBKR_*`.
6. An 8-K accepted at 09:30 ET is `post`. One accepted before 09:30 ET on a full trading day is `pre` (AR-001).
7. Opening price above `entry_reference_price × (1 + PEAD_MAX_GAP_PCT / 100)` returns `ENTRY_GAP_EXCEEDED` and creates no proposal.
8. The strategy spec's example tick, 81.40 × 1.02 = 83.028, quantizes inward to 83.02 at a 0.01 tick. T1's 83.03 is a supplied bound, not this rounding step.

## Expected output

`tests/research` exits 0. The report status for these fixtures is research-only or insufficient, never `PAPER_ELIGIBLE`.

## Blocked evidence

E02, E03, Q2. AR-006 remains DRAFT (C14). Do not freeze the Wilder ATR seed.

## Out of scope

Scans that place tickets, Evidence Brief prose that changes numbers, and live or paper submission.
