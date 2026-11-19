# WP02 — investment book

**Status:** HOLD. Depends on WP01 merged and on a separate owner release if the hold was limited to WP01.

**Requirements:** AR-005 import and statement rules. AR-007 capability facts only as stored evidence refs, not the public page. Acceptance H1–H4, BT2, K4–K8.

**Depends on:** WP01.

**Owner:** accounting.

**Broker write:** none. Ingest uses staged files or a fake source in tests. A real broker read or a real statement is E07 and is not this packet.

## Deliverable

Stage observations and publish a book snapshot.

- Identity is environment, account or plan, source, and native event ID, revision, or dated file digest.
- Instrument identity is a plan-scoped fund ID or instrument ID. Display ticker is not the key. Two untickered funds in one plan stay distinct (BT3).
- Full snapshot: stage, check control totals, and replace atomically, including removals. Delta: change only declared rows and their dates.
- Re-import of the same digest is idempotent and does not advance the as-of time.
- Unknown classification stays unknown. It is not cash and not zero (H3).
- Coverage, completeness, source time, received time, and effective time are stored separately. A CSV timestamp is not receipt time.
- Paycheck lines keep source-specific batch identity. Employee and employer amounts are not pooled into one election verdict (BT2, K4–K8).

## Permitted paths

`app/models/book*.py`, `app/services/book*.py`, `app/routers/imports.py`, `migrations/**`, `tests/book/**`, and fixtures copied as values from the intelligence oracles. No `app/brokers/**`.

## Principals

Scoped ingest reader. Account reader may read the published snapshot. Publisher and signer grants cannot import or read another scope.

## Negative tests

1. H4: a full file with only a ticker and no observation date or control total is staged. The previous book is unchanged. No executable decision exists.
2. H4: a confirmed account, date, USD full snapshot, evidence ref, and reconciled totals publish one snapshot and preview removals.
3. H4: a later one-row delta changes only that instrument. Reupload of the same evidence does not duplicate rows or move the as-of date.
4. H2: uploading the same dated file twice yields identical units and does not complete a plan twice.
5. H2: replacing a full snapshot removes holdings absent from the file. A one-row amendment does not remove unrelated positions or refresh their observation date.
6. H3: an IRA whose value is entirely UNKNOWN asks for classification and does not claim idle cash. Reserved cash stays outside spendable cash.
7. BT2 / K6: employee 60/40 on 1,000 with a 600 stock line and a separate 300 employer line remains `AWAITING_POSTING`. A positions-only poll does not change that verdict.
8. K5: a finalized 600/400 employee deposit on the 1,000 payroll is `POSTING_MATCHED` for the employee batch. The 300 employer line does not verify the employer election.
9. K4: holdings can reconcile while source or effective payroll is absent. Paycheck verdict is `NEEDS_EVIDENCE`.
10. K7: an 800 deposit split 480/320 matches 800. It is not an election discrepancy against a 1,000 projection.
11. K8: importing K5 twice does not double the match. A correction that moves 400 from bond to stock appends `POSTING_DISCREPANCY` and keeps the prior receipt.
12. A partial page, conflicting full snapshot, wrong source, or control-total mismatch does not replace a complete book.

## Expected output

The H1 balances load as observations and reproduce total 459,809, equity 315,028, bonds 32,781, cash 112,000, with equity underweight versus 70%. This packet does not emit the exchange plan. That is WP03.

Platform command: the WP01 `pytest` command plus `tests/book`. Exit non-zero if any negative test is inverted.

## Blocked evidence

E07. A fixture tie-out is not a supported production account workflow.

## Out of scope

Choosing the H1 trades, gateway intents, drift alerts, and public marketing copy.

## Conflicts

C2, C7, C13. Do not key a fund by ticker. Do not add a watchlist.
