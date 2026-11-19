# WP07 — decision surface contract

**Status:** HOLD. Backend portion only. UI implementation is outside this repository.

**Requirements:** AR-007 ENTRY-1–7 where the API serves them. AR-001 read model for signal stage. Acceptance U1, U2, U3.

**Depends on:** the WP03, WP05, and WP06 contracts for the records it reads. A feature appears in the payload only when that packet's evidence says it is supported.

**Owner:** design and API.

**Broker write:** none. Narrative generation cannot change numbers or grants.

## Deliverable

Read models and a sanitized public capability projection.

- Public lookup keys by provider, account type, jurisdiction, environment, and task. Status is one of the qualified evidence results: not verified, planned, or unsupported when that is what the register says. It does not infer eligibility from an institution name or from a paper run (ENTRY-2).
- Public responses contain no account alias, order, balance, token, or customer reference (ENTRY-1).
- Authenticated home payload ranks unprotected or unknown order, then unresolved manual or broker outcome, then material data gap, then actionable plan or eligible trade, then no action (U2). A failed holdings read is not "on target".
- Trading payload shows signal stage and reason separately from ticket and order status. A failed scan keeps the last stage and marks it stale. It does not erase an existing order (AR-001). There is no manual add or remove of a watchlist (C13).
- Detail shows binding constraint, account, mode, bounds, and observation time. Manual and gateway remain mutually exclusive actions (ENTRY-6, X1).
- U1: the same stored decision rendered with the model absent or present has identical financial terms. Model text is a separate field.
- Unknown enum values are returned and marked disabled.
- Stable receipt IDs match WP06. User attestation is not a confirmed fill.

## Permitted paths

`app/routers/public.py`, `app/routers/decisions.py`, `app/services/projection*.py`, `tests/surface/**`.

Forbidden: order submission, prompt templates that return numeric authority, and any Next.js tree.

## Principals

Anonymous for public lookup and liveness. Reader for scoped decisions. Signer is a fact on the ticket, not a power this packet grants. Publisher cannot read another account's portfolio (U3).

## Negative tests

1. ENTRY-1: anonymous public payload and cache keys contain none of the forbidden fields. A deep link to another scope returns a safe denial without revealing that the resource exists.
2. ENTRY-2: a provider with read evidence and no gateway evidence serializes those tasks separately.
3. U1: two renders, model output present and absent, deep-equal on quantity, price, risk, and allowed actions.
4. U2: an unprotected position outranks a household "within band" line. A holdings read failure suppresses the on-target flag.
5. ENTRY-5: empty because the scan found nothing is a different code from empty because the scan was stale, and from research-only.
6. ENTRY-6: a manual attestation receipt stays unverified.
7. A request that asks the model endpoint to change size leaves the stored ticket unchanged.

## Expected output

`tests/surface` exits 0. UI walkthroughs for keyboard and narrow screens stay in the frontend repo and are not claimed here.

## Blocked evidence

E09 for public commercial claims. E04, E05, and E07 for marking a task verified. This packet publishes the stored evidence status. It does not create that evidence.

## Out of scope

Pages, session cookies, and NextAuth. Identity routes remain on the frontend. This API validates the credential the frontend presents. WP01's auth dependency is the place that check lives. This packet does not invent a second login.
