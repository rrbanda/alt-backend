# AR-002/003 — independent protected Alpaca Paper execution test

Migration `0022` allows a separately funded, single-use operator ticket through
the same `app.postfill_worker` used for scheduled entries. There is no strategy
or signal row on the test ticket. Eligibility tests of scheduled strategies
remain at issuance. Subsequent source changes revoke the ticket's dispatch
release in PostgreSQL. The adapter uses the quote policy in the frozen
manifest, not a strategy name or a runtime feed fallback. Legacy pending
entries without the release/quote terms cannot start a new broker attempt.
Previously dispatched orders remain eligible for lookup and protection.

Prerequisites: a separate `paper-conformance-…` installation, migrated persistent
database, a verified Alpaca Paper account, and the paper-host binding.
Set `ENVIRONMENT=paper`, `TRADING_MODE=PAPER`, `BOT_MODE=PAPER`, owner subject,
`POSTFILL_PAPER_ENABLED=true` and `PROTECTED_TEST_MAX_USD` (USD cap including
the fee allowance, at most 1000). The default cap is zero. The exclusive gateway
needs an OPEN gate, current verified settled funding/household risk, matched
full long-only cash book, single-account mandate, no open orders or other commitments,
and an enrolled owner Ed25519 public key. Source these through the trusted
accounting/identity process. Do not seed a broker-connected DB with fixtures.

With migration `0024`, unrelated long positions are allowed. The shared-account
preview signs their inventory digest (native asset IDs and exact share quantities)
and a distinct policy, `OPERATOR_PROTECTED_SHARED_PAPER_V1`. The selected asset
must be absent. The gateway compares the entire inventory with Alpaca before
submission. Sector capacity is conservatively the least remaining capacity
among covered sectors. Cash must already be verified settled after commitments.
A signed empty-account preview still requires an empty account. Neither policy
authorizes disposal of existing positions or cancellation of unrelated orders.

Migration `0025` supports the separately approved `ONE_SHARE_ALPACA_BALANCES_V1`
funding rule. Set `PROTECTED_TEST_ALPACA_BALANCES=true` on the dedicated API and
gateway to select it. Preview and authorization read `/v2/account`, verify
native identity and match cash plus reconciled exposure to equity. For one
share, the limit price plus maximum fees must fit both the installation cap and
`min(cash, buying_power) - mandate cash reserve`. The worker checks fresh
balances before the POST. The signature binds the balance terms; the receipt
labels settlement unknown. No settlement statement is required for this profile.
Fresh reconciled book, risk and owner-signature requirements still apply.

In that deployment, `python -m app.protected_paper_cli prepare ACCOUNT ASSET_UUID
SYMBOL LIMIT STOP FEE_ALLOWANCE` emits exact canonical manifest bytes. Review
the native account, one-share cap, prices, post-fill protection gap, IEX quote
policy and expiry. Sign the exact bytes outside the gateway with the enrolled
owner key. `python -m app.protected_paper_cli authorize KEY_ID SIGNATURE_HEX`
reads those bytes on stdin. It verifies the current book and signature and
commits the exclusive claim, reservation, intent and protective procedure.
The returned pending ticket ID is not a broker acknowledgment.

The isolated worker dispatches during regular hours; the entry preflight
rechecks account, asset, price, signer/revocation, evidence and gate before the
POST. One native client ID identifies the attempt. On timeout or restart the
worker looks it up rather than resubmitting. Confirm an independent fill activity
and position before placing a GTC stop for filled units; the stop must be
observed working. No timed liquidation is included. Keep monitoring open
positions and unknowns. The account claim is retained even after closure.

For E04 retain the broker order ID, independent execution IDs and working stop
receipt, marking any unobserved cases outstanding. A missing fill or rejected
order does not qualify protection. Simulator receipts are not broker observations.

## HTTP clients (contract 0.10.0)

In the dedicated conformance installation, both POSTs require an authenticated
owner desk assertion and `Idempotency-Key`. The desk bridge accepts the same paths
for a signed-in OAuth owner, with the browser's same-origin check. FastAPI alone
owns funding and signing validation. The CLI remains available.

```bash
# BASE is the backend origin; ASSERTION is the owner's short-lived desk assertion.
# Set desk ACCOUNT, Alpaca ASSET UUID, SYMBOL, LIMIT, STOP, FEE and enrolled KEY_ID.
umask 077
PREVIEW_KEY=$(uuidgen)
curl --fail-with-body -sS "$BASE/api/v1/protected-paper-orders/preview" \
  -H "Authorization: Bearer $ASSERTION" -H "Idempotency-Key: $PREVIEW_KEY" \
  --json "$(jq -n --arg a "$ACCOUNT" --arg id "$ASSET" --arg s "$SYMBOL" \
    --arg l "$LIMIT" --arg p "$STOP" --arg f "$FEE" \
    '{accountId:$a,assetId:$id,symbol:$s,limitUsd:$l,stopUsd:$p,maxFeeUsd:$f}')" > preview.json
jq -j .canonicalManifest preview.json > manifest.json
```

Review `manifest.json`, then sign its exact bytes with the enrolled Ed25519 key
outside the service. Do not add a trailing newline or send the private key.

```bash
openssl pkeyutl -sign -rawin -inkey "$OPERATOR_PRIVATE_KEY_FILE" -in manifest.json -out approval.sig
TICKET=$(jq -r .ticketId preview.json)
curl --fail-with-body -sS "$BASE/api/v1/protected-paper-orders/authorize" \
  -H "Authorization: Bearer $ASSERTION" -H "Idempotency-Key: $TICKET" \
  --json "$(jq -n --arg p "$PREVIEW_KEY" --arg k "$KEY_ID" \
    --arg s "$(xxd -p -c 128 approval.sig)" \
    '{previewKey:$p,enrolledKeyId:$k,signatureHex:$s}')"
curl --fail-with-body -sS "$BASE/api/v1/tickets/$TICKET/receipt" \
  -H "Authorization: Bearer $ASSERTION"
```

Preview returns `200` without creating a ticket. Authorization returns `202`
with the pending ticket and polling URL only after its DB transaction succeeds.

For local API-only operation use `scripts/local_paper_api.py` from the backend
Python environment. It reads the existing local assertion configuration; the
desk server does not have to run. `accounts`, `enroll-account`, `sync ACCOUNT`
and `receipt TICKET` do not submit orders. `preview ACCOUNT ASSET_UUID SYMBOL
LIMIT STOP FEE` returns the manifest; keep the JSON private. Sign its exact
bytes with the separately enrolled key as above, then use `authorize
PREVIEW_JSON KEY_ID SIGNATURE_FILE` (raw binary signature). The isolated
conformance worker does not consume strategy jobs. A bounded account sync is
an observation, not an approved risk release.
On a lost HTTP response, retry the identical authorization with the same key.
The replay returns the original pending acceptance; use the receipt for current
broker status. Changed terms under a reused key return `409`. An expired
preview cannot authorize a new order.
