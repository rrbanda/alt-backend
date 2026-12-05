# Existing-account Paper release decision (AR-002/003/004, BT1, E04)

**Disposition: withhold release.** Operator runbook for monitoring build
`0042-integrated`. The broker account status and Altoguarda entry gate have
different owners. `scripts/momentum_readiness.py` runs against this runtime
and its migrated database. Run from the backend checkout:

```sh
podman exec -i alpharadar-momentum-paper-executor python - <scripts/momentum_readiness.py
```

Read `broker`/`brokerSuspendTrade` for broker permissions;
`equityCertificationRef` for the independently reviewed risk source;
`markedRiskCharge` versus `riskBudget` plus holdings for portfolio risk;
`activeOwnerKeys`, `executionMandateMatches` and `unrevokedGrantCount` for
authorization; and `bracketProcedureRelease` for E04. A count is never a verified
executable grant. An error or missing read is unavailable, not a pass.

1. **Risk reviewer:** retain the original response, reconstructed candidate,
   immutable minute archive and independent replay report. Withhold certification
   while effective postings, opening inventory, or transition evidence are
   unresolved. To reconsider, attach broker-originated inception cash/inventory
   and effective postings (including corrections); explain all disputed residuals
   and retained/excluded observations; replay to current cash and units; verify
   loss latches and high-water mark. Record scope, account, source and candidate
   hashes, reviewer identity, rationale, effective time, expiry and revocation.
   No runtime certification is created by this document.
2. **Portfolio owner:** approve fresh, exact terms only after reviewing retained
   and sold quantities, stop, limit, time-in-force, authorization expiry and
   aggregate residual capacity. See `docs/external-position-actions.md`. A
   reduction fill is not protection on the remainder. Re-read positions,
   nested and flat orders, activities, prices and full risk before a new entry.
3. **Owner key:** the owner retains their Ed25519 private key. An operator first
   verifies the public-key fingerprint with the actual owner via an independent
   channel. The owner signs RFC 8785 bytes of an enrollment `terms` object:
   `purpose=ALT_MOM_OWNER_KEY_ENROLLMENT_ONLY_V1`, `mode=PAPER`, exact owner,
   scope, desk, nativeAccount, publicKey (hex), unique UUID keyId, issuedAt,
   expiresAt (both aware ISO timestamps). Use `scripts/enroll_momentum_owner.py`
   with `--desk`, `--native`, `enroll --packet FILE --trusted-fingerprint SHA256`
   on the approved installation, or `revoke --key-id ID`. Only the public terms
   and hex signature enter the packet. The operator needs the expected
   fingerprint independently of the packet. The scope key identifies a signer;
   the separate mandate and subsequent ranked grant bind financial authority to
   the exact account, approved limits, certification and procedure. See
   `docs/existing-ranked-bracket.md`. Revocation does not cancel native orders.
4. **Procedure reviewer:** first approve a distinct test mandate (account,
   profile, named instrument, exact order terms, maximum exposure, cutoff,
   reconciliation and cleanup procedure). Require risk headroom and an
   explicitly authorized test gateway before submission. A strategy ranked
   grant is not a test mandate, and approving a bounded test is not E04
   sign-off. Record native parent/client and child IDs, quantities, fills and
   activities, stop/target coverage, cancel/recovery observations, terminal
   shares, cash and final fees. Label any path not observed, including partial
   fills, as unverified. Independent review of these receipts precedes strategy
   procedure release. A genuine strategy signal still needs its own grant.
