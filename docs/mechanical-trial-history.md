# Quarantined AAPL history (Paper only)

**Release disposition: NO-GO for entry.** Migration `0053_trial_history`
creates empty, append-only evidence tables. There is no backfill, successor
grant, executable successor ticket, API, worker switch, or new executor ACL.
AR-002/003/004, BT1/BT3, ADR-0001/0002 apply.

## Why keep the one-account fence?

At `e5b17d6`, `standing_probe.compile_once` writes one `standing_probes` row
and one gate per account. `dated_trial.observe` tests absence by native ID;
`standing_probe.check` joins grant by native and ticket; `standing_grant`
reads one probe for swing proof; `standing_sleeve.portfolio` takes the latest
sample for that account; `standing_swing` excludes the incumbent probe when
checking reservations. `validation_worker.probe_cycle` recovers **all**
claimed legacy tickets; exit marks can change the desk gate.
`validation_book.first_entry_book` requires the first slot. Stop/recovery,
local administration and diagnostics also use the legacy gate and tickets.
Changing uniqueness or reusing the gate would violate these assumptions.

`mechanical_pairs_v2` pins the original ticket/client and its **historical**
UNKNOWN separately from the current handoff view. The DB accepts at most
one proposal for that native account, with its own digest and client-ID
namespace. A proposal never enters `paper_validation_tickets`. Late evidence
can identify the original without editing its pinned history. A missing order
in a supplied snapshot is not proof of non-transmission.

## Evidence calculation

`mechanical_history.execution_book` is shared by the actual legacy disposition
and timed recovery paths. It deduplicates identical execution messages, rejects
conflicts and binds cumulative native quantities to independent activities.
The size attributed to a ticket is buys minus its sells. Native inventory
is only a cross-check. Swing proof and its validated fees policy are unchanged.

`mechanical_replay.replay` serializes evidence writers on the pair, ties
each identified parent to its exact client and original nested bracket,
checks the combined inventory, and journals identities and execution hashes.
An independent unknown sell persists across replay. Stop and target reserve
the larger alternative leaves. A protection gap, foreign fill/order, late
parent, or changed/missing history blocks. Notices and blockers must commit
before the result is used; this private service does not own the transaction.
Errors are not a clean observation. Each missing or canceled parent retains
its unfilled buy capacity. `check_capacity` applies the original hold before
the existing fresh price, cash, risk, sector and slot preflight. Planned loss
to a stop is not a guaranteed loss ceiling.

## Trusted close and successor preflight (0054)

`mechanical_receipts.capture` owns two short database transactions. First it
claims the phase, commits, and only then performs fixed-origin Paper GETs.
A second transaction records the result. A killed collector leaves a consumed
claim and no usable result. `scripts/mechanical_close_receipt.py` accepts only
the original ticket ID. No schedule, login, permissions or job is installed.

The close must occur on November 24 **at or after 16:05 ET** on host, broker
and database clocks. It requires no successor proposal. The preflight checks
the committed close reference before claiming; it runs in the five minutes
before the successor's dated 09:30 ET exchange opening. Checks bind the account
at both ends, enumerate all-status global and AAPL orders since midnight of
the original session, reconcile open orders and inventory against paginated
inception activities and booked cash, and look up each exact client. A full
500-order page is ambiguous and blocks. Any order observed in the interval,
including a canceled one, blocks. Only JSON `40410000 / order not found` on
the exact lookup's HTTP 404 is recorded as `EXACT_404`. Other errors, including
a 404 reading a found parent's nested legs, cannot support a consistent result.

The verifier recomputes the canonical digest, checks the immutable result
writer (DB `session_user`), native binding, DB claim/result timestamps,
outcome, exact queries' evidence and phase linkage. Both phases require
the same initial cash/activity history. Close alone does not clear UNKNOWN.
At entry the chain also requires the preflight boot and stream generation,
the one-minute window, the original stop epoch and absence of a pair latch.
`owner_review` renders release-pinned, ticket-specific terms and two-share
fee-adjusted exposure only after a verified close. It issues no grant.

## Restart and successor claims (0055)

Empty, private successor consent/revocation and one-shot command tables link
an entry to its own client, grant, verified close, preflight and DB-clock entry
window. Each exit claim requires its predecessor. `stage_authority` is an
internal control-only transaction: it rechecks the existing pinned account,
the close, review digest and future window. No host action, worker invocation
or new DB privileges are installed. `handoff_check` returns `eligible=False`
even for an otherwise consistent authority/receipt chain.

`mechanical_gateway.recover` uses the scope and native account/asset fence,
reads committed intent history, and looks up the two parents and exact claimed
exit clients using GET only. Reconciliation can continue after expiry. Nested
OCO target and stop are a pair, separate from the original siblings and IOC.
A corroborated sell reduces only that ticket's lot. Exact not-found after an
entry or sell claim is unresolved; no second attempt is emitted. A confirmed
cancel/expiry does not release potential late sells. For example, one original
pair, an expired IOC and one recovery OCO can still reserve three potential
sells; one share held cannot justify reporting that as fully protected.

## What still prevents admission

1. No actual broker or deployment qualification of the GET adapter, receipt
   principal, or close/preflight pair. Collection needs an isolated, directly
   authenticated `alt_paper_receipts` login with narrow column-level inserts,
   no mutable evidence/authority privileges and Paper-only GET egress. Never
   import a later account snapshot as the original close. Preflight requires
   a live stream; production isolation must bind the collector's boot/stream
   to the final gateway without granting that gateway receipt-writing rights.
   `eligible` remains false even for a consistent chain.
2. No separately authenticated host action or actual successor consent exists.
   The implementation needs a reviewed way to bind advance consent to bounded
   terms before the next opening quote is available; a fixture's prospective
   exact limit is not evidence of tomorrow's executable quote. The November
   24 grant cannot be reused. No account alert is waived.
3. There is no v2 transmit path or automatic claim writer.
   The existing timed exit now obtains the legacy scope lock then a native
   account/asset lock and repeats its bounded independent book read inside
   both. A future v2 gateway must use the same lock order, positively exclude
   stale writers and recheck adverse evidence and reservations inside the final
   handoff fence. Certify finality for prior sells, live quote/IOC pricing,
   fresh capacity, time boundaries and committed-claim/crash behavior before
   any replacement quantity can be sold. The ledger supports original bracket,
   one timed IOC and its linked recovery OCO; other exit forms fail closed.
4. Before activation, qualify mixed-version executor exclusion, stop/epoch and
   stream changes, crashes immediately before/after each handoff, exact
   provider evidence, restricted principals and independently restarted
   reconcilers in a disposable deployment. Fixture results do not establish
   broker behavior, original transmission, or readiness.
