# WP05 — shared risk and commitments

**Status:** HOLD. Depends on WP02. An actionable strategy ticket also depends on WP04 and on Q2. Household plan reservations can be tested from WP03 fixtures without a PEAD signal.

**Requirements:** AR-004 limit checks. AR-002 preflight inputs that the gate must see. Acceptance T1, T2, T3, BT3.

**Depends on:** WP02 snapshots. WP04 only when the ticket comes from a strategy signal.

**Owner:** risk.

**Broker write:** none. The gate returns a decision and a reservation. It does not call a broker.

## Deliverable

Server-side sizing on one frozen book.

- Lock order when persisting a claim: gate, household capacity, sorted funded accounts, ticket legs, reservations. Lock even when capacity is currently unused.
- T1: equity 72,000, moderate fraction 0.005, budget 360. Bound 83.03, stop 75.80, distance 7.23. Result 49 shares, planned loss 354.27, notional 4,068.47. Fifty shares is a decline. The stop is not a guaranteed fill.
- T2: household equity 100,000, direct-sector cap 25%, existing sector 22,000, pending same-sector reserve 1,339.40 counted once. Remaining capacity 1,660.60. Result 20 shares, planned loss 144.60. A pending manual sale adds no spendable cash.
- T3: two concurrent claims on the T2 remainder reserve at most 20 shares in aggregate. Zero funded equity or a zero household denominator is blocked, not CLEAR. One share over the budget is a decline. A limit tick that would exceed the allowed gap rounds inward or declines.
- Client-supplied equity, sector, price authority, and risk percentage are ignored.
- Beta is not applied as correlation (C9) until Q2 says otherwise.
- Cancelling a confirmed commitment recomputes from a fresh snapshot. It does not enlarge a signed ticket.

## Permitted paths

`app/services/risk*.py`, `app/services/commitments*.py`, `migrations/**` for reservation rows, `tests/risk/**`.

Forbidden: broker clients, account-wide liquidation (C8), and mutation of historical snapshots.

## Principals

The command API evaluates as the authenticated scope. The signer is not required to compute a preview. A preview is not an authorization.

## Negative tests

1. T1 and T2 exact integers and decimals above.
2. T3 race: two sessions, one capacity pool, sum of reserved shares ≤ 20.
3. Interleave a full snapshot replacement. The in-flight claim conflicts or revalidates (BT3).
4. Zero denominator returns blocked.
5. A 49-share T1 result that ignores a tighter cash or fee cap is a failure once that cap is supplied. The oracle says apply cash, fees, and remaining caps independently.
6. Regime fraction read back from the database equals `0.005` exactly (BT3).
7. LLM tool output that asks to raise `RISK_PER_TRADE_RISK_MODERATE` leaves CONFIG and the decision unchanged (AR-004).

## Expected output

`tests/risk` fails if T1 returns 50 or T2's two racers reserve 21 or more shares together.

## Blocked evidence

Q2 for strategy-ticket promotion and for the correlation method. Q5 for treating a stale snapshot as executable. E06 is not this packet.

## Out of scope

Channel claim, signature verification, and dispatch. Those are WP06.
