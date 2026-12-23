# ADR-009: Multi-strategy coexistence (ALT-ORB-01, D2 allocator, ALT-SWING-01)

**Status:** Superseded in part by ADR-010. Per-strategy ownership (tables, controls, metrics) stands.
The dedicated account per strategy is replaced, from P5 on, by one strategy host with virtual ledgers
and symbol claims on a single paper account: Alpaca allows 3 paper accounts per login.
**Date:** 2026-12-23

## Context

Two strategies already share one Alpaca paper account:

- **ALT-ORB-01** is intraday. It is flat at the close, long-only (`RULE_MANIFEST` `direction: long_only`), and uses DAY orders.
- **D2** is the monthly allocator. It trades only IVV/IEF/BIL with market-on-close orders.

They coexist because their symbol sets are disjoint and ORB is flat overnight.
`ALTOGUARDA_ORB_ACCOUNT_DEDICATED=false` makes ORB's sweep and orphan close alert,
rather than sell, untracked long shares.

ALT-SWING-01 holds long positions in common stocks for days to weeks, with GTC stops.
On the shared account that breaks several assumptions:

1. **Netting.** Alpaca holds one net position per symbol. If ORB buys a symbol swing holds,
   the two strategies' quantities merge into one broker position.
2. **Shares reserved by orders.** A swing GTC stop reserves its shares. ORB's own stop or exit
   on the same symbol can then be rejected as insufficient quantity
   (`scripts/broker_semantics_check.py`, check 3). ORB's position would be left unprotected,
   which is the most serious hazard.
3. **ORB's safety paths read broker quantity:**
   - the intraday sweep (`orb_risk.intraday_sweep`);
   - the EOD flat check (`orb_eod._still_held_positions`);
   - the start-up orphan close (`orb_cleanup`, which looks at symbols ORB traded in the last
     10 days).
   Swing shares in an ORB symbol would raise false alerts or block ORB's EOD flatten.
4. **Buying power.** It is shared, so one strategy can starve another.

## Options

**A. A dedicated Alpaca paper account for swing (recommended).**
- Swing runs with its own key pair and `ALPACA_EXPECTED_ACCOUNT_NUMBER`.
- No netting, no ORB code changes, and the account equity is the strategy's equity: a free
  ledger cross-check.
- Cost:
  - one more secret set in the alt-infra vault;
  - account-number checks per role;
  - reporting across two accounts.
- To verify: the number of paper accounts Alpaca allows per login.

**B. Shared account with a cross-strategy symbol lock.**
- A `strategy_symbol_claims` table that both ORB and swing must hold before ordering a symbol.
- Requires changing ORB's entry path (a safety change, allowed under F-0007), and its
  characterization pins.
- Still leaves buying-power contention and the shares-reserved-by-orders problem.

**C. Shared account, swing excludes ORB's universe.**
- ORB's universe is chosen fresh each morning, so overlap can't be ruled out in advance.
- Rejected.

## Decision (proposed)

Option A. Whatever the account choice, each strategy owns:

| Concern | ORB | D2 | Swing |
|---|---|---|---|
| Tables | `orb_*` | `alloc_*` | `swing_*` |
| Rules digest | `alt_orb.RULE_MANIFEST` | `allocator/d2.py` | `swing/rules.RULE_MANIFEST` |
| Controls | `orb_controls` (`global`) | `ALTOGUARDA_ALLOCATOR_ENABLED` | `swing_controls`: pause / resume / kill |
| Process | `orb-worker` container | `allocator` container | `swing` container (same pod) |
| Metrics port | 9108 | 9109 | 9111 |
| Broker account | shared paper | shared paper | dedicated swing paper (A) |

Swing gets its own controls: `python -m app.swing.control pause|resume|kill`, acting on
`swing_controls` and audited in `swing_control_events`. `app/orb_control.py` and
`orb_controls` are not edited, so alt-infra's existing gated executor commands are unchanged.

Swing also gets its own broker secret files (`swing_broker_*`, a separate mount) and a
mandatory start-up account-number check. `ops/portable/runtime.py` today reads one fixed set
of broker files for every trading role, so without this a `swing` container in the orb-worker
pod would load ORB's account.

## Consequences

- No change to `app/orb_*.py` under option A; ORB's tests and pins must pass unchanged.
- alt-infra:
  - a second set of broker secrets;
  - the `swing` container;
  - a scrape job;
  - a deploy-contract role;
  - the `setup_db` version pin.
- The desk, dashboard and alt-agi read three strategies. Each event and metric carries a
  `strategy` label.
