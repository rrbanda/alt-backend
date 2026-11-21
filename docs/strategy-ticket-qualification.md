# STRAT-002 automatic paper tickets (AR-002 / AR-004 / AR-006)

`funded_issuer.issue` checks qualification before creating a ticket or consuming
cash or grant capacity. The release in `sec_qualification.RELEASES` pins the
exact completed paper trial, report, registered study, policy, independent
review reference and expiry. The report must contain passing measured gates
and dated net portfolio / SPY total returns for each preregistered window.
Basic and reference require separate releases. No release is configured.
This verifier consumes reviewed research; it does not perform the study.

The ticket binds the report digest, quote policy, account, asset, shares, limit,
stop, and expiry in its canonical manifest. Its expiry cannot exceed the review
expiry. The managed worker verifies the claimed manifest and the full staged
entry at send claim and immediately before broker submission. It checks current
authority, capacity evidence, and broker conditions without loading a research
report or selecting a signal again. An independent owner-signed protected
paper ticket uses its own authorization and needs no strategy release.

Apply migration `0023` with workers stopped. It revokes pre-0023 SEC entry
permits because they lack reviewed evidence; it does not backfill approvals,
cancel orders, release reserved funds, or remove protective stops. A correction
to a linked research trial revokes its entry permits in the same transaction.
Reconcile previously attempted entries against broker evidence before resuming.
Downgrade is refused when it would discard a ticket's qualification digest.

The synthetic releases in `tests/tickets/test_funded_issuer.py` exist only in
the test process. Operational use still requires independently reviewed E03
evidence, verified funding and current account-specific owner authority.
