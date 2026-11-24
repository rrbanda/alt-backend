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

## What still prevents admission

1. No trusted adapter yet supplies a durable, complete after-close receipt
   **and** a fresh successor preflight (all statuses, global and AAPL lists,
   both exact client lookups, verified not-found versus error, full activity
   pagination, cash and inventory). The replay API accepts fixture observations.
   `eligible` is always false, including on a balanced two-ticket book.
2. No local owner grant binds both IDs, accepted uncertainty, worst-case two
   shares, release, session, deadlines, stream generation, stop epoch and exit
   window. The November 24 grant cannot be reused. No account alert is waived.
3. No v2 gateway owns a committed entry or per-ticket successor exit intent.
   The account/asset exit fence must span all possible writers, including the
   legacy original. Recheck adverse evidence and reservations inside the final
   handoff fence. Confirm IOC/recovery lineage, cancel/late-sell and ambiguous
   ACK behavior before any quantity can be sold. The private ledger currently
   accepts original bracket lineage only; other native exits fail closed.
4. Before activation, qualify mixed-version executor exclusion, stop/epoch and
   stream changes, crashes immediately before/after each handoff, exact
   provider evidence, restricted principals and independently restarted
   reconcilers in a disposable deployment. Fixture results do not establish
   broker behavior, original transmission, or readiness.
