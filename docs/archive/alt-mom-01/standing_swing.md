# Standing Paper swing integration (AR-001/002/003/004; BT1/BT3)

`app.services.standing_swing.tick(desk, native)` is the dedicated validation
worker hook. Call it even after ordinary expiry/disable so existing positions
remain observable. The general momentum worker does not run standing positions.
Only an owner-enabled swing grant with version `ALT-MOM-01.1.0.0` and
`swingProcedure=ALT_MOM_STANDING_RANKED_BRACKET_V1` selects the standing
bracket procedure. No existing signing key, ranked approval, or reviewer release
supplies that authority. The separate mechanical IOC/fallback policy does not
change the swing's session-15/earnings close.

At 09:45 ET, a complete published preceding-session scan and its archived
provider batch must agree, including signal IDs, assets, rank, configuration
and source digest. The confirmed mandate provides reserve, sector, tick and
fee terms. Recheck the current earnings calendar and original quote window.
The rank-order allocator reserves the entire batch atomically under the
installation fence. The scope/desk/session key remains exclusive with old
openings. Fees consume cash, per-trade risk and aggregate risk. External
holdings and their assets are excluded from ownership. AMZN is ineligible.

## Required producer contracts

* `standing_grant.active` validates the account-specific owner grant and gate
  row 1 at epoch zero. Entry checks use the current grant and match its ID
  to the originating authorization. Management uses `for_entry=False` and
  the exact original `grant_id`. A subsequent emergency gate write prevents
  either kind of handoff. No code opens or resets the legacy gate.
* `standing_grant.require_validation(db, scope, desk, native)` must return
  the immutable account-bound final receipt digest backed by the mechanical
  entry, independent verified protection, exit, activity tie-out and final
  fees. No fill, an ACK, a completed label, or a local fixture is insufficient.
* `standing_sleeve.capture` retains a fresh, reconciled native observation
  in the append-only `momentum_risk_reads` table for every regular-session
  minute from the original baseline. `standing_sleeve.publish` ties the
  complete minute sequence to current broker activities, actual holdings,
  per-position order IDs, coverage and fee evidence, then writes a `RiskSnapshot` in scope
  `settings.gate_scope + ":standing-sleeve"`, `funded_account_id=desk`,
  with `as_of_utc` from the actual observation. It must not write into the
  ordinary account risk namespace. `momentum_marks` must have:

  - `sourcePolicy=STANDING_SHARED_SLEEVE_V1`, `native`, `baselineRef`
    (`digest` of the immutable `standing_sleeves.baseline`),
    `mechanicalReceipt`, `historyRef`, `historyComplete`, `blockers`,
    `dailyLossPaused`, `drawdownLatched`;
  - `equity`, `sessionStartEquity`, `peakEquity`, `freeSleeveCash`,
    `openAndReservedRisk`, `occupiedSleeveAssets`, `sectorExposure`.
    Monetary values are USD decimal strings. Attribute mechanical and swing
    charges, actual executions, external flows, reserved cash, protection
    and fees from the original baseline. Establish past valuations and
    latch history; never initialize from the latest grant or account equity.
    Require known sector coverage (explicit zero if verified unused).
  - `nativeBookRef=standing_swing.native_ref(account_sample)` and
    `positionLedgerRef=digest(sorted([[position.id, position.state,
    position.observation], ...]))` over prior standing positions, including
    terminated ones. During handoff exclude positions of the already
    reserved opening. Foreign commitments, unresolved orders/ownership,
    missing historical coverage, changed inputs or stale observations veto.

No missing minute is backfilled. Missing actual fee evidence for an open
execution set or closed position blocks the next entry. The replay charges
the whole known fee after the first fill for downside and conservatively
uses the gross open value for peak comparisons. Same-day sale proceeds
remain unavailable; native account cash/buying power can only lower
capacity further. Other open orders, unresolved transitions, unexplained
activity in a sleeve symbol, or an unverified replacement stop block entry.
Changed sibling orders/holdings may conservatively skip later ranks rather
than assume capacity is intact. No 09:45 signal is rolled forward.

## Verification

`tests/tickets/test_standing_swing.py` uses a migrated disposable PostgreSQL
database and offline transports. It checks one allocation under contention,
lower actual cash than account/sleeve equity, committed claim before handoff,
disable between claim and handoff, origin-only continuing authority and a
subsequent emergency generation. Its offline observations pass through the
mechanical classifier, final-fee settlement, persisted sample chain, grant
verifier, minute collector and sleeve mark producer. `test_standing_sleeve.py`
exercises a transient breach, recovered equity, missing fees/minutes,
historical share mismatches and foreign executions.
The ranked-opening,
momentum-worker and native-momentum suites cover the existing profiles.
