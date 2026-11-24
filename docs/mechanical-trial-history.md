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
the close, review digest and future window. The 0056 successor installation adds the local owner action and opt-in worker. `handoff_check` verifies authority only; fresh broker checks and a committed single-use intent are still required.

`mechanical_gateway.recover` uses the scope and native account/asset fence,
reads committed intent history, and looks up the two parents and exact claimed
exit clients using GET only. Reconciliation can continue after expiry. Nested
OCO target and stop are a pair, separate from the original siblings and IOC.
A corroborated sell reduces only that ticket's lot. Exact not-found after an
entry or sell claim is unresolved; no second attempt is emitted. A confirmed
cancel/expiry does not release potential late sells. For example, one original
pair, an expired IOC and one recovery OCO can still reserve three potential
sells; one share held cannot justify reporting that as fully protected.

## Single-use entry release (0056)

Only after an independently verified close may the local control process pin a
next-session proposal. `prepare_successor_review` derives the exact bracket
from the prior close and ATR; it cannot issue a grant. The review digest binds
both tickets, the account, image, date, reserve for two possible fills and
KEEP_ORIGINAL_EXIT_TERMS. Only the explicit host `approve-successor` action
accepting that uncertainty can commit the grant. Never run it during install.

The receipt collector starts with the owner action and waits for the dated
09:25 minute. It records the executor's PostgreSQL lock owner, boot and stream
generation via a separate login. At 09:30 the worker checks the grant and
receipt chain, holds the shared scope and asset locks, verifies both exact IDs,
rebuilds current terms, reserves the original possible share, and validates
cash, clock and quote. Only the stack frame that commits ENTRY may send. A
lost ACK, restart, or consumed claim never repeats the POST. At cutoff only
an independently rechecked, wholly unfilled successor parent may be canceled;
a cancellation request does not prove a terminal result. Mark-to-market races,
missing evidence, incomplete protection or mismatched terms can forfeit the trial.
The critical incident and unknown sell holds still block further exposure.

Provision `scripts/successor_acl.sql` only on an account-bound installation
with the original restricted control, receipt and executor roles in place.
Keep worker and preflight containers stopped until human approval. Qualification
requires the real close receipt and next-session preflight at their actual
times. Fixture passes do not establish a broker fill or protection.
