# WP03 — household plan and receipt

**Status:** HOLD. Depends on WP02.

**Requirements:** AR-005 rebalancing math, tax-routing preference, and manual verification. Acceptance H1–H3 replay. K1–K3 remain comparison cases and do not create orders.

**Depends on:** WP02 published snapshots.

**Owner:** product and quant.

**Broker write:** none. Manual instructions have no broker route. A 401(k) path cannot construct an order object.

## Deliverable

A deterministic planner over one frozen snapshot, mandate revision, and config hash.

- Inputs are server-side: confirmed targets, cash classification, fund menu, increments, reserves, and prohibited sales. Client-supplied weights and buying power are ignored.
- H1 reference route, only when the menu and cent denomination match the oracle: IRA exchanges 6,838.30 into equity fund E and 82,171.25 into bond fund B. Remaining IRA cash 5,990.45. Household after-state 321,866.30 equity, 114,952.25 bonds, 22,990.45 cash. Taxable sales zero. No 401(k) instruction. No gateway intent.
- A different menu or denomination returns infeasible or residual. The planner does not relax the no-sale constraint.
- Use customer-confirmed custom weights. Do not publish Conservative, Moderate, Growth, or Aggressive presets (Q3).
- Equality with `AUTOPILOT_DRIFT_THRESHOLD_PCT` does not raise a review. The deviation must exceed it (T3).
- Receipt states are awaiting evidence, statement-supported, discrepancy, or partial. A reported completion without a statement stays awaiting evidence (H2). The same market value in bond C instead of B is a discrepancy even when class weights match.
- Paper simulation, if present, is evidence class `PAPER_SIMULATION`.

## Permitted paths

`app/services/plan*.py`, `app/routers/plans.py`, `app/schemas/plan*.py`, `migrations/**` for plan and receipt revisions, `tests/plan/**`.

Forbidden: `app/brokers/**`, order submission, preset seed data, and any update of WP02 observation rows.

## Principals

Authenticated account reader may preview. Enrolled human may accept a manual instruction set. That acceptance reserves capacity and writes instructions. It does not create a gateway intent. Operator cannot sign.

## Negative tests

1. H1 numbers above, frozen clock, no fees and no deposits.
2. Invert the menu so E or B is absent. Result is infeasible. Taxable holdings stay unchanged.
3. A 401(k) leg never produces an order row. A test that requests gateway submission for that account is rejected and leaves zero intent rows.
4. H2: both exchanges reported done with no statement stays awaiting evidence. A later matching full statement completes once. A second upload does not complete again.
5. H3: UNKNOWN IRA value produces a classification request and no idle-cash proposal.
6. Q3: a request that omits confirmed target weights returns no recommended target.
7. Running the planner twice on the same snapshot, mandate, and config yields the same legs.
8. A model-supplied commentary field cannot change quantities.

## Expected output

`tests/plan` passes under the WP01 command. A wrong H1 share of cash, a taxable sale, or a gateway row fails the suite.

## Blocked evidence

E07 for any claim that a real household was planned. Q3 for presets and cash findings. Q4 for multi-client mandates.

## Out of scope

IBKR execution, lot-sale tax advice beyond the labeled estimate rate in CONFIG, and the PEAD ticket.
