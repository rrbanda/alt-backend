# Paper underwriting reference publisher

AR-001/002/004, WP04/WP05 source qualification, WP08 recovery. This is a
private read-only reference origin for the resolver, independent of execution.
Nothing is published on install. The only broker calls during refresh are
Paper `GET /v2/account` and `GET /v2/assets/{asset UUID}`. `serve` makes none.

## Required evidence for each UTC day

The data owner supplies a **prequalified** UTF-8 JSON packet. It has exactly
four keys: `record` (the proposed `instrument_underwriting.RecordV2` wire
object) and three lowercase SHA-256 strings: `licensedGicsReview`,
`completeAccountScheduleReview`, `gridReview`. Store the exact bytes of each
review and each document referenced by `record` under its digest filename in
a private evidence directory. Independently authorize the SHA-256 of the
whole packet (raw bytes) in a protected scheduler input. **Do not compute the
approval pin from the inbox at refresh time.** The qualification authority
and its independent source reviews are the trust boundary; a digest verifies
bytes, not licensing, authenticity, or the truth of a transcription.

* **GICS:** the reviewer must confirm license/redistribution rights for this
  private audience, independent source identity and vintage, security identity
  crosswalk to the Alpaca UUID/symbol, listed common-stock classification and
  exact GICS sector. `us_equity` alone does not establish common stock. Preserve
  the licensed observation bytes (`sectorEvidenceSha256`).
* **Fees:** confirm the effective account-specific Alpaca schedule, account
  UUID, order form, whole-share US stocks, currency, date and notional coverage
  (at least USD 5,000). Retain the underlying schedule and account verification
  (`feeEvidenceSha256` identifies the schedule/evidence bundle). Attest that
  the transcription includes every applicable charge and its side, units,
  min/cap, rounding and execution basis. Require distinct `SEC`, `TAF`, `CAT`,
  `COMMISSION`, and any additional applicable codes. Zero requires affirmative
  evidence. Unsupported tiers, uncertainty about pass-through/clearing fees,
  or inability to represent the complete schedule means no packet. A generic
  rate table or “commission free” advertisement does not verify an account.
* **Grid:** [Alpaca Trading Orders, limit/stop order price precision](https://docs.alpaca.markets/docs/trading/orders)
  documents at most two decimals for prices at or above USD 1. Review and
  hash the actual document used that day (`tickEvidenceSha256`) and its
  applicability. `priceTickUsd="0.01"` with
  `tickSource="ALPACA_COMPATIBLE_ORDER_GRID"` represents the submission grid
  for that price band only. It is not a claim about an exchange's minimum
  quotation increment. If independently verified for that instrument,
  supply `regulatoryTickUsd` and raw digest `regulatoryTickRef` together;
  otherwise omit both. Require compatibility with any known native price
  increment. Quantity increments never establish price precision.
* For all three, the as-of time is **today's actual independent observation or
  verification**, not an old document re-stamped by a job. Keep original
  source dates, reviewer, identity, scope, units, and mapping in the private
  reviews. All three timestamps must be on the UTC record day and no later
  than `effectiveAt`. Use a bounded `validUntil`, no later than next UTC
  midnight. Earlier expiry applies when entitlement or schedule expires first.

Only the V2 `record` is served: `feeScope=STRESS_RESERVE_ESTIMATE` and
`feeModel=STRESS_2X_SELL_V1`. The resolver prices the reserve for the actual
entry limit and size using one-share executions, per-side rounding and
twice-entry sale price. This is an estimate, not a maximum possible fee.
The publisher does not issue a `maxRoundTripFeeUsd`, select symbols or size
positions. Do not qualify sub-dollar order legs using this grid evidence.

## Pre-session refresh, serving and withdrawal

From the backend checkout, use the commands below with arguments delivered
by the operator's protected configuration. No production inputs are bundled.
Use one supervised invocation **per prequalified identity** on each trading
session, after today's source verification and `effectiveAt`, early enough to
check availability before the consumer session opens (schedule in
`America/New_York` using the trading calendar). Never carry forward yesterday's
pin or record. A failed/missing identity has no substitute. Monitor per-identity
exit code and actual GET status; alert the owner if unavailable before cutoff.

```sh
python -m scripts.reference_publisher --store "$STORE" refresh \
  --native "$ACCOUNT_UUID" --asset "$ASSET_UUID" \
  --packet "$PACKET" --approved-sha256 "$APPROVED_PACKET_SHA256" --blobs "$BLOBS"
python -m scripts.reference_publisher --store "$STORE" serve --port 8108
python -m scripts.reference_publisher --store "$STORE" withdraw \
  --native "$ACCOUNT_UUID" --asset "$ASSET_UUID" --day "$UTC_DAY"
```

`GET /v1/alpaca-paper/YYYY-MM-DD/{native UUID}/{asset UUID}.json` returns
identity-encoded JSON and a quoted SHA-256 ETag. Matching `If-None-Match`
gets 304 only after checking current availability. Missing is 404,
withdrawn/expired is unavailable (410); busy or damaged storage may return
503. All reference responses use `Cache-Control: no-store, no-transform`.
The process binds loopback. For resolver use, place it behind a restricted,
TLS-validated HTTPS origin, configured in `MOMENTUM_UNDERWRITING_ORIGIN`;
preserve the path, status, body and ETag; disable redirects, compression,
proxy caching (including stale-on-error) and identifying URL logs. Never
expose the storage directory via a static file server. UUIDs are not access
control. Restrict network callers, use a read-only store mount for `serve`
and supply **no broker credentials** to the server. Only the standalone
refresh process needs the read adapter's pinned Paper environment/account.

Use an existing private POSIX filesystem directory with reliable local
`flock`, hard links, atomic rename, file and directory fsync. Fresh files
are owner-only: use the owner's read-only mount or a scoped ACL for serving.
Store state and evidence off the ephemeral service filesystem. Keep evidence
and the approved packets in licensed, access-controlled archival storage.
No account balances, credentials, or raw evidence are served. The store has
the original dated record, qualification hash, minimal native eligibility
facts and the observation time. Do not manually replace or remove files.

Refresh disables serving under an exclusive identity lock before validating
inputs. The final ready pointer is published only after the dated archive is
durable. A crash during validation leaves that identity unavailable; restart
using the **identical** packet after checking the sources. A restart reads
durable state, never regenerates missing inputs. A changed valid daily record
withdraws the old one permanently. On any material source change, license
revocation, or removal from the vetted set, run `withdraw` immediately even
if a replacement is unavailable. A tombstone survives retry and restart;
publication must wait for a new day. For restoration after disk loss, keep
the origin offline until the latest state, archives and all withdrawals have
been reconciled. A stale backup is not authoritative.

**Outstanding operational evidence:** rights and independent same-day extracts,
account-bound complete rate card and review, grid review, independent approval
channel, authorized native reads, and actual private-origin conditional GET,
pre-session refresh/alert, withdrawal and restore drill. Offline tests
(`python -m pytest -q tests/test_reference_publisher.py`) do not qualify any
data source, account or deployment.

### Isolated first AAPL procedure (AR-002/004)

For this path only, refresh with `--aapl-probe` and schema
`ALPACA_PAPER_AAPL_MECHANICAL_V2`. Omit all four sector fields. Replace
`licensedGicsReview` with hashed `commonStockIdentityReview`; retain
`completeAccountScheduleReview`, `gridReview` and underlying evidence.
The private GET path is `/v1/aapl-probe/{day}/{native}/{asset}.json`.
`withdraw --aapl-probe` targets only this namespace. No synthetic sector
is assigned. The ordinary swing resolver rejects the probe schema even if
served under the wrong path. A one-share, empty strategy book keeps the
entire permitted notional below the sector cap, independent of classification.
This inference is not valid for a shared portfolio with other sleeve positions.
