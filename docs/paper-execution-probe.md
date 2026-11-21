# Operator-only Alpaca Paper execution sandbox (AR-002 / BT1)

This gateway supports one signed, one-share simple DAY limit buy in an empty
dedicated paper account. There is no strategy, attached stop, model tool or desk
route for it. A fill can leave an open simulated position. Manage that position
in the paper dashboard. Keep the separate strategy capability `UNSUPPORTED`.

Use a separate operator deployment and persistent PostgreSQL database; migrate
to `0013`. Do not use an ephemeral database or restore an old ledger to repeat
a probe. Configure `ENVIRONMENT=paper`, `TRADING_MODE=PAPER`, `BOT_MODE=DISABLED`,
`INSTALLATION_ID=paper-probe-…`, and the normal paper credentials/expected account
through your secret manager. Set `PAPER_PROBE_MAX_USD` to an explicit notional
cap (default zero). Set `PAPER_PROBE_SIGNER_PUBLIC_KEY` to the enrolled operator’s
32-byte Ed25519 **public** key as 64 hex characters. Keep the private key with
the human signer, outside this process.

During regular hours, choose your own symbol and maximum price. `prepare` only
reads Alpaca, verifies the account is empty and checks asset, clock and quote.
Review the exact manifest, especially `account`, `limitUsd`, `quantity`,
`protection` and `expiresAt`. Only sign if you intend to authorize this specific
unprotected paper buy. The manifest expires in two minutes.

```bash
umask 077
python -m app.brokers.paper_probe prepare "$SYMBOL" "$LIMIT_USD" > manifest.json
```

The human signer can sign the exact manifest bytes (no trailing newline) using
OpenSSL 3: `openssl pkeyutl -sign -rawin -inkey "$OPERATOR_PRIVATE_KEY_FILE" -in manifest.json -out approval.sig`.
Only after approval, the operator runs
`python -m app.brokers.paper_probe submit manifest.json approval.sig`.
The network request is made after a known successful claim commit, with no
automatic retries. A concurrent submission, a changed client ID, or a restarted
process cannot consume another attempt on this account in the same ledger.

On lost acknowledgment or crash, run `python -m app.brokers.paper_probe reconcile`.
It verifies the account, retrieves the original client order ID from the ledger,
and performs a provider lookup. A lookup miss or unavailable provider remains
`UNKNOWN`; do not resend. Reconciliation remains available with the cap set to
zero. Provider-reported fill quantity is not independent execution/fee evidence.
No positive E04 strategy qualification follows from this experiment.

### Trading desk

On the dedicated owner desk set `NEXT_PUBLIC_PAPER_ORDER_SANDBOX=1` at build time,
and deploy the matching server-side `ENVIRONMENT=paper`, `TRADING_MODE=PAPER` and
`INSTALLATION_ID=paper-probe-…`. On the operator page `/sandbox/paper-orders`, enter a symbol and limit,
download the exact preview, sign it using the command above and supply the
signature as hex (`xxd -p -c 128 approval.sig`). Keep the private signing key
outside the browser. **Place signed paper order** invokes the same gateway as
the CLI. **Check order status** works across reloads and after uncertain responses.

HTTP clients use `POST /api/v1/paper-orders/preview` with `symbol` and `limitUsd`
and an owner-scoped `Idempotency-Key`. Submit `previewKey` and `signatureHex` to
`POST /api/v1/paper-orders/submit` with the preview's `clientOrderId` as the
intent key. Recover via `GET /api/v1/paper-orders/status`.
