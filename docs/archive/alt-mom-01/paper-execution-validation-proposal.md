# One-shot execution check (separate candidate release; AR-002/004, E04, BT1/BT3)

Purpose: exercise the actual `momentum_session` Paper adapter and lifecycle
worker with a separately identified validation position. A successful result
is broker conformance evidence, never a strategy selection or return sample.

Proposed local review: one share of GILD common stock on the existing bound
Paper account only, one named regular trading session, 10:00–10:05 ET, one
attempt total. Bind the resolved native asset, session date, image, stop epoch,
account, quote feed and absolute maximum entry price (at most $250) in the
reviewed consent. No standing or repeated validation authority.

Require a reconciled account with no ranked or validation position/working
claim, no unknown activity except the separately verified historical reserve,
no open SPY orders or shares, and no unresolved risk gate. Hold the ranked
slot and the shared submission lock; charge actual sleeve capacity and loss
limits. Require a fresh positive uncrossed IEX bid/ask, spread ≤15 bp and
regular session clock. Use the current ask rounded down to cents (skip if not
executable on grid), never above the reviewed ceiling. Native one-share GTC
buy-limit bracket; stop 1% below limit rounded up; target 2R above limit.
Entry-to-stop distance plus estimated fees ≤$3. These are planned amounts,
not guarantees on stop fills. No market orders or standalone exit fallback.

Persist the unique validation intent and dispatch claim before POST. On any
uncertain response perform lookup only. At 120 seconds cancel a confirmed
wholly unfilled parent once; if a fill wins, verify the bracket and manage the
owned share. Allow natural bracket exit across sessions; no guaranteed finish
date. Halt on ambiguous protection. Reconcile both children, exact executions,
inventory, posted fees and cash; keep provisional net and final net distinct.

**Unavailable in the pinned #34 image.** The candidate adds a dedicated review
and consent table and a unique attempt per receipt. The Mac review freezes the
named session, asset, quote, exact prices and assessed reserve. Acceptance
requires the displayed hash within 60 seconds and before underwriting expiry;
only the shared executor can insert the execution attempt. The evidence class
is `EXECUTION_VALIDATION_ONLY`. A recurring grant is a health interlock, not
positive order authority. Fills can race cancellation, and an outage can leave
the parent working beyond 120 seconds. No retry, fallback sell or guaranteed
time-to-flat may be inferred from an approval.

The disconnected `tests.tickets.validation_once_clone` rehearsal calls the
production review, consent, seed, worker, HTTP adapter and ledger against a
separate PostgreSQL restore. Its labeled fixtures exercise a lost response,
a fresh interpreter with a failed exact lookup, verified native children,
natural exit and posted-versus-reserved costs. None of these are provider order
receipts. Before installing this follow-up, qualify the pinned #34 deployment
on the operating account, review this change and schedule the image transition
without interrupting risk-minute capture. Only a fresh local review for an
eligible session can authorize the one-shot test.
