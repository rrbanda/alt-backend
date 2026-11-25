# AR-002/004: protected commissioning admission

`PROTECTED_LEGACY_COMMISSIONING_V1` is a release-bound, local-owner policy. It
binds the original fill and native bracket, the external account inventory and
the unresolved ticket to the forward risk epoch. It grants **no** order writes
on the commissioning instrument. The ranked slot remains limited to one share.
The prior epoch's uncertainty and all recorded risk breaches remain material.

The legacy heat is the greater of cost-to-stop and mark-to-stop (floored at zero)
times verified quantity plus $0.06. Round the charge up to a cent. The remaining
ranked capacity is limited by both the $10 ranked aggregate and the $16.44
combined ceiling. The separate $16.68 historical reservation brings the total
modeled ceiling to $33.12. Stop execution does not bound actual loss.

Admission validates independently read parents and both native children,
inventory, working orders, account identity and activity-to-cash reconciliation.
Allocation binds to the verified legacy state. Final handoff checks that state
and the latest risk capacity again. A sale changes ownership and cannot reuse
the old opening's proof. SPY remains the strategy benchmark and market filter.

BT1/BT3 evidence: `COEXIST_SCENARIO=1` in the guarded, network-isolated
`forward_clone_activate` and `forward_clone_sessions` restore rehearsals. These
exercise protected activation, idempotent restart, a no-signal session, a
fixture-ranked opening, prewrite race, concurrent natural exit, protection and
provisional accounting. Provider acceptance still requires a genuine ranked
Paper trade and terminal reconciliation.
