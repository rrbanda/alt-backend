# WP06 — ticket lifecycle and adapters

**Status:** HOLD. Depends on WP05, a recorded Q1 disposition for any live or multi-leg gateway grant, and Q5 before an actionable ticket uses unqualified inputs.

**Requirements:** AR-002, AR-003, AR-004 kill switch. Acceptance X1–X7, BT1, BT4.

**Depends on:** WP05 reservations. Signer policy for gateway authorize. Adapter evidence E04 and E05 before any real broker call is treated as conformance.

**Owner:** execution and security.

**Broker write:** the gateway path may send only after a known committed intent and a known committed dispatch claim. This packet's default tests use a fake adapter that records calls. A real Alpaca or IBKR call is out of this packet until the owner authorizes that environment and attaches E04 or E05. Simulator output is neither.

## Deliverable

One ticket revision, one winning channel.

- Operations from `ticket-interfaces.md`: read, `claim-manual`, `manual-observations`, `request-manual-clearance`, `authorize`, `decline`, read receipt. `/api/proposals` is not a second authorization path (C16).
- Manual claim writes instructions and a reservation. It writes no gateway intent.
- Gateway authorize checks mode, identity, risk, expiry, source revision, and commitment revision under the WP05 lock order. It consumes the single-use grant and appends one intent in the same transaction as the audit and outbox rows. The response after commit is pending, not filled.
- Dispatch worker, separate session: commit `DISPATCH_STARTED`, then call the adapter outside the database transaction. Unknown commit outcome is inspected. Lease expiry does not redispatch.
- Lost acknowledgment stays UNKNOWN. Recovery reads native orders and executions under the original account and reference, matches units, checks protection, and appends one receipt (BT1, X2, X5).
- Partial fill books confirmed units only. Protective quantity below the fill raises an urgent incident and blocks new exposure (X3). Duplicate fill events do not double the shares.
- Kill switch closes the new-entry gate and preserves existing protection (X7). It does not liquidate external holdings and does not cancel every child (C8).
- Paper and live adapters are separate modules and separate settings. A paper credential cannot submit into live (AR-002). Alpaca construction asserts paper. IBKR is not constructed when mode is paper.
- Idempotency: same key and same terms return the same receipt. Same key and different terms conflict (BT7).
- BT4: a killed notification consumer, after restart, delivers one incident per account. Replay does not create a second financial action. No subscriber submits a broker order from an event.

## Permitted paths

`app/services/tickets*.py`, `app/services/dispatch*.py`, `app/brokers/port.py`, `app/brokers/fake.py`, `app/routers/tickets.py`, `migrations/**`, `tests/tickets/**`.

Real `alpaca.py` and `ibkr.py` stay out until a later release of this hold names the paper or live environment. The port can exist.

Forbidden: credentials, `PAPER_AUTO_APPROVE=true` in default settings, redispatch on timeout, and updating immutable WAL events (C3).

## Principals

Account-authorized human for manual claim and clearance request. Enrolled signer for authorize. Gateway worker for send. Reconciler for observations. Monitor has no trade permission. Reader cannot sign. Publisher cannot place orders (U3).

## Negative tests

1. X1: two concurrent claims, manual and gateway. One wins. If manual wins, intent rows for the gateway are zero.
2. X4: wrong signer, wrong account, wrong mode, one altered leg, expired approval, superseded snapshot, or insufficient funds voids the action and writes the reason. No compensating order.
3. X5 / BT1: committed intent is visible to a second session before the fake adapter is called. Crash after dispatch claim leaves UNKNOWN. Fake adapter call count stays at the first send. Failed commit leaves the call count at zero.
4. X2: adapter returns success and the worker dies before the observation commit. Restart links the stored reference. It does not send again.
5. X3: 12 of 49 fill with protection covering fewer than 12. Position quantity is 12. A duplicate fill event leaves it at 12. New exposure is blocked.
6. X6: attestation `never_placed` or `cancelled_at_provider` retires the ticket and releases nothing. A balance-only statement releases nothing. After a matched open-order history, only the confirmed unused remainder is released. A late fill reopens the discrepancy.
7. X7: freeze with external holdings, a partial managed entry, and a child stop. New entries stop. External units are unsold. The child remains.
8. BT4: two accounts with the same alert text get two incidents. Cache flush does not collapse them. Replay does not call the adapter.
9. A protective child that was inside the original authorization reconciles its fill without a new signature (AR-002). A discretionary exit that was not in that authorization requires a new exact approval (AR-003).

## Expected output

`tests/tickets` exits 0. Any test that counts a second adapter send after UNKNOWN fails the suite.

## Blocked evidence

E04, E05, E06. Q1 for live baskets and for any liquidation beyond the preauthorized child. Q5 for stale inputs. A green fake-adapter run does not close those IDs.

## Out of scope

Real broker conformance, production paging, and UI screens.
