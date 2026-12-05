# 0044 disabled-deployment readiness: AR-002/003/004, BT1 / E04

The ten `UNCONFIRMED` failures shared one pre-existing test-clock cause.
The `0043` baseline used source and migrations copied from the running
`0043-timed-oco-disabled` image. Both runs used the same two test modules
(compared byte-for-byte before the fix), `tests/conftest.py`, Python virtual
environment, and disposable PostgreSQL server. Each test got a fresh DB
migrated to the version under test. No operational DB participated.

| Test case (parameters abbreviated) | Original fixtures: 0043 / 0044 | Corrected fixtures: 0043 / 0044 |
|---|---|---|
| Signed filing `gateway_cycle` | fail / fail | pass / pass |
| Managed fills `entry_only` | fail / fail | pass / pass |
| Managed fills `auction` | fail / fail | pass / pass |
| Managed fills `revoke_during_cancel` | fail / fail | pass / pass |
| Managed fills `stop_exit` | fail / fail | pass / pass |
| HTTP preview → authorize → receipt | fail / fail | pass / pass |
| Independent protected ticket `False-empty` | fail / fail | pass / pass |
| Independent protected ticket `False-shared` | fail / fail | pass / pass |
| Independent protected ticket `False-broker_balance` | fail / fail | pass / pass |
| Independent protected ticket `False-other_over_cap` | fail / fail | pass / pass |

**Trace:** the mock broker recorded a buy fill using the host wall clock on
Saturday, Nov 21 ET. Stable client-ID lookup returned the accepted parent
after lost ACK. The fill activity matched its native order ID. Open sell IDs
included the same native stop as the persisted working protection lot; covered
units matched owned units. A representative partial fill had 3 bought, 3
owned and 3 covered; a one-share receipt had 1, 1 and 1. In the instrumented
baseline, `reconcile()` calculated `CONFIRMED`; `timed_exit_review.session_twenty()`
then rejected the non-session entry date. `incident(EXIT_CALENDAR_UNKNOWN)`
correctly changed the projection to `UNCONFIRMED`. Across repeated reconciliation
cycles the trace recorded that precise transition 19 times. No missing stop,
client-ID collision or Alpaca REST change was needed to reproduce it.

**Fix:** scope an exchange clock to the open-session mock in the affected test
workflows. Map elapsed time to Friday Nov 20, 2026 at 10:00 ET and call the
real `review()` function. Wall-clock authorization TTLs, timestamps in the order
and activity records, staleness checks, ownership checks, and all original
assertions remain in effect. Real non-session dates still fail closed in
production; the independent calendar test also exercises a holiday. No
production-code or migration edits were necessary for this fix.

**Verification:** baseline matrix above; 25 targeted tests passed including
all three generation-zero PAPER_AUTO tests, stop ordering, lost ACK, restart
and time-exit coverage. Complete suite: **417 passed, 1 skipped**. That opt-in
provider test separately passed with configured Alpaca Paper secrets and an
isolated migrated DB; only provider GETs were performed. The test credential
was not available to the offline suite.

**Decision:** regression gate cleared for a separately authorized **disabled**
0044 deployment. No deployment or owner enablement has been performed by this
change. Confirm the same gate row and generation before any subsequent release;
an intervening stop makes the one-shot exception unavailable. Broker execution
of the Nov 23 procedure remains unverified.
