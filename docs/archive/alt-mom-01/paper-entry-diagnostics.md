# AR-002 / BT1: reading a Paper entry attempt

Use a restricted database session. `paper_entry_diagnostics` is an append-only
diagnostic table keyed by ticket, attempt and stage. The executor can insert the
six receipt fields and read back only its attempt reference. No API, raw
request, response body, exception message or credential is added. Do not export
ticket/client identifiers or account evidence to issue trackers or logs.

* `BLOCKED_BEFORE_SUBMISSION` means this attempt stopped before the HTTP call.
  The stage distinguishes the gate/claim, final book, fence, callback and last
  deadline check. A consumed claim can still have this result.
* `FINAL_CHECKS_HANDOFF_INTENT` commits under the fences with the already
  claimed client ID. The worker rechecks freshness before calling HTTP. A crash
  here leaves `SUBMISSION_OUTCOME_UNKNOWN`; intent does not prove bytes were sent.
* `HTTP_NO_RESPONSE` records a call without a usable response, including timeout
  or cancellation. `HTTP_RESPONSE` records the status code. Only a matched
  successful parent response with a native order ID and recognized status gives
  `SUBMITTED_ACKNOWLEDGED`, or `REJECTED` for explicit rejection with zero fills.
  Generic 4xx, including duplicate IDs, 5xx and malformed responses stay unknown.
* Join by ticket to `paper_validation_order_reads` for independently reconciled
  parent status, fills and subsequent disposition. The existing
  `paper_validation_handoff_status` view identifies only a correlated parent
  observation. An acknowledgment does not establish a fill, protection or closure.

A missing event is not evidence of rejection or permission to retry. A process
death or unavailable database may prevent the last row from being recorded.
The original observations remain intact; there is no backfill. Migration 0052
depends on 0051. Stage code disabled; do not migrate an operational database,
start a worker, grant access, or replay an order as part of diagnostic review.
