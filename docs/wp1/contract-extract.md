# WP-1 contract extract

Read on 2026-11-18 from the intelligence working tree described in [README.md](README.md). This file records requirement ID, acceptance ID, owner, and whether the path may write a broker order. It is an index. The intelligence documents remain the source.

Source order when documents disagree: `AGENTS.md`, then approved contracts, then issue acceptance, then DRAFT docs. `docs/03-contracts/backend-transactions.md` is the persistence design. `docs/04-delivery/backlog.md` is DRAFT. Use WP01–WP08, not M0–M4, as the implementation packets.

Stack locked by `skills/implementation/be-stack/SKILL.md`: Python 3.12, FastAPI 0.115+, PostgreSQL 16, SQLAlchemy 2 async, Alembic, Pydantic V2 `Decimal`, Redis 7, Alpaca paper only, IBKR live only behind a separate gateway, Ed25519 plus RFC 8785. No new library without a DEC update. The scheduler sentence in that skill is conflict C5.

## Requirement matrix

| ID | Status in spec | Owner of the backend slice | Acceptance | Broker write |
|---|---|---|---|---|
| AR-000 | Per-issue readiness | Platform. WP01. | Agent finds linked requirements, negative tests, and dependencies. Unresolved safety decisions stay blocked. Live trading changes need independent risk and security review. Paper and live isolation is explicit. | None. Readiness is a gate, not an order path. |
| AR-001 | READY. DEC-02, DEC-04, DEC-05. PRD AR-F02. STRAT-001-PEAD. | Quant and data. WP04 for the signal. WP07 for the read model. | Scan is reproducible. Missing data blocks with a reason. No-candidate briefing says no trade. Article text cannot grant execution. Gap above `PEAD_MAX_GAP_PCT` yields `ENTRY_GAP_EXCEEDED` and no proposal. DEC-21 classifies 8-K before 09:30 ET as pre, and 09:30 ET or later as post. S1–S3. P1, P3, P4. Strategy Watchlist continuity is in the uncommitted AR-001 edit. | None on the scan. A signal is not an order. |
| AR-002 | READY. DEC-01, DEC-03, DEC-06, DEC-07, DEC-08. | Execution and security. WP06. | One ticket, one channel (X1–X4). Exact single-use approval. Timeout becomes UNKNOWN and is queried. Paper credentials cannot submit into live. An already authorized protective child reconciles without a fresh approval. | Gateway path only, after a committed intent, and only when Q1, Q5, E04 or E05, and the hold allow that environment. Manual path writes no broker order. |
| AR-003 | READY. DEC-01, DEC-07. | Execution. WP06. | Partial fills book actual shares. A fill without protection is UNPROTECTED, urgent, and blocks new exposure. Duplicate fills stay idempotent. Restart reconciles before new orders. P5. X3. | Recording and reconciliation read broker state. A new protective order is a separate authorized gateway action. |
| AR-004 | READY. DEC-06, DEC-07, DEC-08. | Risk. WP05 for limits. WP06 for the kill switch. | Breach blocks with a reason. Stale quote, unknown buying power, unsupported instrument, or session failure blocks a new live order. Drawdown pause stops new entries. Kill switch preserves existing protection. Gap fills use the actual price. LLM output cannot change policy. T1–T3. | The gate itself does not submit. Emergency closure is conflict C8 and stays unavailable until Q1 names exact authority. |
| AR-005 | READY. Owner approved 2026-11-18. PRD AR-F01. | Product and quant for the plan. Accounting for the book. | Deterministic plan. 401(k) instructions never enter the order pipeline. IRA and taxable gateway execution is a later authorized path. H1–H3. K1–K8. Q3 blocks the old uninvested-cash rule. | 401(k) and other manual accounts: no. Connected IRA or taxable: only through WP06 after approval. Paper simulation is `PAPER_SIMULATION`, never `BROKER_CONFIRMED`. |
| AR-006 | DRAFT. DEC-05 and DEC-15 cited. Awaiting owner sign-off. | Quant. WP04. | Same inputs, same output. No lookahead. Holdout used once. Gross and net reported separately. Status is computed by thresholds. The module has no live order credentials. S4. P1–P7. | None. `PAPER_ELIGIBLE` is blocked by E02, E03, and the DRAFT status. |
| AR-007 | WP-1 experience target. Public commercial claims need E09. | Design and API for the capability projection. WP07. UI stays out of this repo. | ENTRY-1–7. U1, U2, U3. Public lookup has no account aliases, balances, orders, or tokens. | None. Lookup does not grant authority. |

## Acceptance index

| IDs | Packet | Broker write | What a wrong result looks like |
|---|---|---|---|
| BT5, BT6 | WP01 | None | Public liveness starts a job, exposes a session, or guesses a broker. Two replicas record two job outcomes. A restore dispatches. Auth is bypassed by a test override. |
| H1–H4, BT2, K4–K8 | WP02 | None | A ticker-only file replaces the book. A duplicate statement advances the as-of date. A positions-only poll or a balance clears an incomplete paycheck. Unknown cash is treated as spendable. |
| H1–H3 replay | WP03 | None on the manual plan | The H1 route sells taxable shares, touches the 401(k), or creates a gateway intent. An infeasible menu is relaxed. Preset weights are inferred. |
| S1–S4, P1–P7 | WP04 | None | A positive gross result passes the gate. A post-announcement consensus revision is eligible. A zero-share size is rounded up. Status is copied from model text. |
| T1, T2, T3, BT3 | WP05 | None | T1 returns 50 shares. T2 returns more than 20. Concurrent claims reserve more than 20 in aggregate. A zero denominator returns CLEAR. |
| X1–X7, BT1, BT4 | WP06 | Gateway only after committed intent | Both channels win. A flush is treated as permission to send. UNKNOWN is resubmitted. Attestation or a balance statement releases capacity. A replayed notification submits an order. |
| U1, U2, U3, ENTRY-1–7 | WP07 | None | Model text changes size, risk, or grants. A failed holdings read renders on-target. Public lookup returns an account alias or balance. |
| BT6 restore, E08 measures | WP08 | None during restore | Writers are enabled before provider activity since backup is reconciled. A green health check reopens the gate. |

## Oracle explanations

These are synthetic. They are not broker observations.

**T1 is 49 shares.** Funded equity 72,000 at the moderate fraction 0.005 gives a risk budget of 360. The ticket is already bounded at 83.03 with a protective stop at 75.80, so planned loss per share is 7.23. Forty-nine shares cost 354.27 of planned risk and 4,068.47 of notional. Fifty shares cost 361.50, which is over the budget. The stop price is not a guaranteed fill.

**T2 is 20 shares.** The same bound meets a household equity of 100,000 and a 25% direct-sector cap, so sector capacity is 25,000. Existing sector holdings 22,000 plus a pending same-sector reserve of 1,339.40 leave 1,660.60. At 83.03 that is 20 shares and 144.60 of planned loss. The pending reserve is counted once. A pending manual sale does not create spendable proceeds. Cancelling a commitment requires a fresh snapshot and a new ticket.

**S4 fails on the net.** Long 100 units from 10.00 to 10.03 is 3.00 gross. Commission is 2.00. Modeled slippage is 2.00. Half-spread on both sides is 1.00. Net is −2.00. If the supplied fills already contain spread and slippage, fill P&L before commission is 0.00 and net is still −2.00. Against 20.00 of authorized risk, net R is −0.10. A positive gross result does not pass the gate.

**X5.** The approval use, reservation, and intent are committed before the adapter is called. A second database session must be able to see them first. The worker then commits `DISPATCH_STARTED` before send. A crash after that claim is UNKNOWN whether or not the broker received the order. The next worker queries native orders and executions. It does not submit again. A failed local commit produces zero broker I/O. A flush inside an open transaction is not that commit.

**X6.** "I did not place this order" and "I cancelled at the provider" append an assertion and retire the ticket from further execution. Neither releases capacity. A holdings or balance statement cannot exclude a resting DAY or GTC order. The reconciler releases only the confirmed unused remainder after matching open orders, cancellations, and executions. A later fill reopens the discrepancy.

**H1, for WP03.** Three manual accounts, total 459,809. Equity 315,028 is under the confirmed 70% target. One feasible reference route, given dollar exchanges to cents and funds E and B, moves 6,838.30 into E and 82,171.25 into B from the IRA cash-equivalent. Remaining IRA cash is 5,990.45. After-state is 321,866.30 / 114,952.25 / 22,990.45. Taxable sales are zero. There is no 401(k) instruction and no gateway order. A different menu makes this route infeasible rather than silently changed.

**BT2, for WP02.** Employee election 60/40 on a 1,000 payroll. A 600 stock line and a separate 300 employer line leave the employee bond leg pending: `AWAITING_POSTING`. A later finalized 400 employee bond line yields `POSTING_MATCHED` for the employee batch. The employer election stays unverified. Moving that 400 to stock appends `POSTING_DISCREPANCY`. No branch creates an order intent.

## Decision queue

| ID | Recommended disposition in the baseline | Blocks |
|---|---|---|
| Q1 | Enrolled owner authorization for every exact gateway leg. Freeze terms in an immutable plan manifest. No discretionary emergency liquidation without separate exact authority. | Live writes, including managed exits outside preauthorized terms. |
| Q2 | Fixed reference stop, bounded-entry sizing, explicit ATR seed, directional gap rule, per-fill cost units, regime version, settlement checks. Beta is not correlation. | Strategy freeze and promotion. |
| Q3 | Customer-confirmed custom weights. After a genuine breach, aim for the exact target inside tradable increments. Show infeasible or residual. Unknown is not cash. | Plan optimization and cash alerts that infer a target. |
| Q4 | Single US owner first. Defer external commercial operation. | Public enrollment and multi-client authority. |
| Q5 | Explicit stale and coverage budgets by display, planning, execution, and verification. Unsupported stays unsupported. | Actionable tickets on unqualified inputs or adapters. |

## Evidence register

E01–E09 have no qualifying platform or vendor run. Fixtures may define offline tests. They do not close these IDs.

| ID | Blocks |
|---|---|
| E01 | Claim of implemented endpoints or a supported stack. Needs this repo's clean build, lock, migrations, contract digest, and file map. |
| E02 | Validated historical and forward PEAD signals. |
| E03 | `PAPER_ELIGIBLE`. |
| E04 | Operational Alpaca paper claim. |
| E05 | Connected live broker action. |
| E06 | Signer and gateway acceptance. |
| E07 | Supported production account or paycheck workflow. |
| E08 | Production readiness. |
| E09 | External or enterprise launch. |

## DEC status observed in `open-decisions.md`

APPROVED: DEC-03, DEC-04, DEC-06, DEC-08, DEC-09, DEC-11 (the file also contains a second status line marking DEC-11 REVISED), DEC-12, DEC-13, DEC-14, DEC-15, DEC-18, DEC-19, DEC-20.

REVISED: DEC-01, DEC-02, DEC-05, DEC-07, DEC-10, DEC-16, DEC-17, DEC-21.

CONFIG values used by the oracles and gates live in intelligence `CONFIG.md`. Agents do not invent values. Fractions that must round-trip include `0.0075`, `0.005`, and `0.0025`. `AUTOPILOT_DRIFT_THRESHOLD_PCT` default is 5.0 percentage points and must not be stored in a scale that collapses it.

## Runtime principals

From `docs/02-architecture/working-product-architecture.md`.

| Principal | May do | May not do |
|---|---|---|
| Ingest reader | Append staged observations | Order writes |
| Researcher / explainer | Read a redacted decision packet | Edit signal, risk, mandate, or approval |
| Note publisher | Publish a validated note | Read arbitrary portfolios or place orders |
| Operator / analyst | Inspect, decline, acknowledge | Receive a signer grant by being an operator |
| Enrolled human signer | Authorize exact bounded terms | Waive freshness, the risk gate, or identity |
| Gateway | Send a signed, preauthorized action after its own committed dispatch claim | Blind retry |
| Reconciler | Record actual outcomes | Treat a narrow poll as clearance of a broader incident |
| Monitor | Page on missed heartbeat or protection | Trade |

Redis may cache display quotes. It is not risk state, gate state, or incident identity. PostgreSQL `NOTIFY` wakes a consumer. Replay of a notification does not submit a broker order.

## Ticket operations proposed for later packets

`docs/03-contracts/ticket-interfaces.md` proposes `/api/v1` operations: read ticket, `claim-manual`, `manual-observations`, `request-manual-clearance`, `authorize`, `decline`, and read receipt. Existing `/api/proposals` routes either delegate to that decision service or stay read-only. WP01 does not add these mutations. The wire schema waits on Q1.
