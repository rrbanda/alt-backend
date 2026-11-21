# AR-002/003/004: first Paper validation ticket (BT1, BT3; E04 outstanding)

`app.validation_worker` is the isolated, single-attempt mechanical worker.
The disabled deployment ships its code but does not launch the write process.
The regular momentum worker has no validation authority. Scope the worker
credentials to the expected Paper host/account; provision neither desk authentication
secrets nor reviewer keys capable of signing in the worker.

`validation_book.account_sample` correlates account identity, trading
configuration, all available activities, booked cash and marked long positions.
For the first ticket reject any open broker order, conflicting reservation,
prior claimed sleeve ticket or changed baseline inventory. Capacity is bounded
by the lesser of cash and buying power and by the $25,000 logical allocation.
This first-probe implementation allows a single whole share, not five active
trades; the initially empty sleeve is never reused after the first claim.
`first_entry_book` requires the current exchange session, IEX quote/size,
expected asset, healthy account-bound stream, and fresh REST observations.

To commission after separate approval:

1. Review the prospective decision and verify its reviewer and evidence
   independently. Only an enrolled independent reviewer can authorize the
   prospective exception. Sign fresh issued/expiry times; no backdating.
   `scripts.validation_control import-recovery` records the signed packet
   without activating a gate. The old freeze remains UNKNOWN.
2. On a deliberately configured approval service obtain the exact activation
   digest of `validation_gate.terms(desk,native,expires,pin)` and the bounded
   ticket digest specified in `approve_ticket`. Use existing authenticated
   desk assertions with `scripts.validation_control activate` and
   `approve-ticket` (stdin for the short-lived bearer, never in argv or logs).
   Refresh approval if terms, generation, expiry, account or policy changed.
3. Only the isolated `python -m app.validation_worker` process may dispatch.
   It commits the claim first, rechecks under the emergency fence and submits
   one GTC regular-session bracket. REST derives financial state; trade updates
   wake the loop and a generation change invalidates the sampled entry.
4. A stop or uncertain acknowledgment leaves the original claim consumed.
   Correlate by client and native IDs, activities, actual quantity, both linked
   exits and flat open orders. Cancel only an independently rechecked wholly
   unfilled parent at cutoff or on pause, with a single durable cancel claim.
   Preserve working protection. An uncovered/ambiguous fill is an incident,
   not authority for a competing sell or a new buy. Gross P&L derives from
   matched fills. Net P&L stays unknown until matched final fee evidence exists.

GTC protection may remain open across sessions; the draft permits no forced
close merely to produce a receipt. No general strategy rank, multi-position
sleeve rollout, or live approval follows from this procedure.
