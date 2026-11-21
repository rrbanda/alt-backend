# ALT-MOM-only retirement: review and rollout

Decision: [DEC-05 amendment](https://github.com/rrbanda/alpharadar-intelligence/pull/1).
Scope: AR-000–007, ADR-0001/0002, BT1/BT3. `cf250b7` is the pre-cleanup
source; `b03e8e1` is the validated executor baseline. For the exact inventory
run `git diff --name-status cf250b7...cleanup/alt-mom-only`.

| Before | After |
|---|---|
| PEAD and SEC scans, ORB rules/Hermes worker, mixed scheduler | One close worker: `python -m app.strategy_worker`; SQL predicate admits only the frozen ALT-MOM version even for previously activated rows |
| Multiple preparation/approval/order workers and fixed-date AAPL one-shot | `python -m app.validation_worker` in standing Paper mode only; one-share dynamic probe then independently scoped swing; swing handoff is `app.momentum_worker.cycle` |
| SEC filing intake, day underwriting, auction, standalone conformance submission, per-opening signer and strategy trials | Implementations and operator launchers removed. Old selections and identifiers cannot enqueue these jobs. Historical migrations, mapped data and scoped read receipts remain. |
| Mixed research/household replay | New decision-replay requests accept household packets only; stored evidence remains readable |
| Multi-strategy examples and configuration | OpenAPI 0.27, Paper-only operator guide, close archive and standing controls; NautilusTrader no longer required |

Keep `app.research.alt_mom`, `standing_swing`, `standing_sleeve`, `free_paper`,
`standing_grant`, `momentum_lifecycle`, `validation_book` and the native
price/protection/exit checks as the financial reference. Remaining historical
model names describe stored data; they are not strategy plug-ins.

## Rollout and rollback

Do not apply the candidate to the shared installation until the **executor
incident ACL** is resolved and tested under the actual executor role. The
baseline incident transaction writes `trading_gates` first; that privileged
write is denied to `alt_paper_executor`, so the alert/freeze can roll back.
Do not grant broad gate update rights as a workaround.

After review, record actual pinned image IDs, gate generation, reservations,
claims, account reconciliation and native working orders; take and restore-test
a private database backup. Drain/stop the old basic observer and scanner,
multi-strategy scheduler and native strategy consumer (including its host
launch agent). Preserve their database and networking. Replace the close feed
and scheduler with the reviewed image, explicitly launch `app.strategy_worker`
in `BOT_MODE=DISABLED`, and replace the reader/API. Recreate the dedicated
executor **stopped** with its original restricted login, frozen gate and no
order authority. Verify negative legacy endpoints, scheduler selection, desk
reads, financial inventory and gate/claim counts before publishing the new
image pin for owner control. No migration or historical row purge in this PR.

If any check fails, stop the new processes. Restore the saved individual image
pins and original network/secret mounts; keep executors and retired jobs
stopped. Do not restore stale database state over newer broker evidence or
clear a freeze as part of rollback.
