# Stock-agnostic ALT-MOM-01 inputs (AR-001/002/003/004, ADR-0001, BT1/BT3)

`scripts.capture_momentum_session --watch` captures each eligible close;
the standing strategy activation publishes the dated desk ranking. The
worker replays that ranking, resolves each asset UUID, uses its original
rank and records the zero-unit reason when terms are missing. Risk and
price rules come from the frozen strategy. The AAPL public schedule is
only consumed by the separate mechanical probe. Neither a test receipt
nor a mechanical-only grant is a standing swing grant.

**Completeness.** Directory names alone cannot establish a complete
common-stock universe. Configure the read-only feed with `ALT_MOM_MASTER_DIR`
and `ALT_MOM_MASTER_PUBLIC_KEY` from a qualified security-master supplier.
For each close it supplies `YYYY-MM-DD.json`, a detached raw Ed25519
`.sig`, and original source bytes at `sources/{sourceSha256}`. The exact
schema is `app.services.swing_universe.Master`. A null asset means an
affirmative no-broker-listing observation; absence is not a crosswalk.
First trading session refers to the security's history, not a ticker rename.
Unresolved listing differences, ambiguous identities, missing history or
unverified earnings cannot yield an executable ranking. No signing key is
shipped. Historical partial archives are never promoted or overwritten.

**09:45 inputs.** Use the already qualified reference publisher described
in `reference-publisher.md`. `MOMENTUM_SWING_REFERENCE_STORE` permits a
read-only local store with withdrawal checks on each lookup. It must be
populated by the data producer from authorized dated sector, fee and grid
sources for the dynamically ranked names and any occupied sleeve assets.
Empty store means no eligible terms. Do not copy the AAPL mechanical
record into this namespace. Only the writer may publish or withdraw.

**Costs.** `PAPER_COST_STATEMENT_DIR` and `PAPER_COST_STATEMENT_PUBLIC_KEY`
bind a read-only statement distributor. An envelope is named by the
canonical digest of `[scope,desk,native,position,digest(executions)]`;
`body` and `signature` are base64. `swing_cost_statement.Final` specifies
the signed UTF-8 payload. Archive broker source bytes by SHA-256 under
`sources/`. The supplier must independently reconcile the account ledger
and attest to the complete set of actually posted costs for exactly the
identified executions. A mixed-day account charge without defensible
attribution is not such a statement. Do not distribute the same posting
twice, allocate pro rata, or attest final zero from missing activities.
Late valid statements can settle a flat position without a new trade.

The local worker uses `headless/swing-reference` and, when
`headless/statement-public.hex` is configured at creation, mounts
`headless/cost-statements` read-only. The feed requires its own security
master mount and trusted public key; do not treat a locally generated key
or a test fixture as a data entitlement.
