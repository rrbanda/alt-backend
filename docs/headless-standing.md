# Local ALT-MOM-01 Paper operation (AR-002/003/004)

The loopback read listener serves `GET /api/v1/paper-service/{view}` for
`status`, `positions`, `orders` (open orders), `fills`, `reconciliation` and
`performance`. The first five describe the gate or native Paper account;
performance includes only attributed swing receipts. Missing actual fees
leave realized net pending. Supply `X-API-Key` from a trusted backend. The
reader has a separate DB login and exposes no command router.

The deployment administrator installs the pinned image and separate reader,
control, and executor DB credentials in Podman. The runtime profile is
`~/.local/share/alpharadar/paper-momentum/headless` (private, local host).
The trust boundary is the private profile's host owner and that owner's
local Podman administration rights. Protect the socket and control-role
secret accordingly. The database checks the authenticated control login;
the host UID is recorded for audit. The reader and worker cannot issue grants.

**Activate.** From `/Users/raghurambanda/workspace/alt-backend` the
administrator runs `python3 -m scripts.alt_mom_admin activate-paper --scope swing` once.
This commits a Paper-only, until-stopped grant for the pinned account and
starts the dedicated worker. There is no enrollment, passphrase, digest
prompt or renewal. A file, service key, broker key, or worker restart alone
does not grant permission. Existing legacy grants keep their original terms.
The new admin swing terms select `ALT_MOM_PAPER_VERIFIED_SUBSET_V2`.
All verified positions and pending buys share one hypothetical bucket. The
entry ceiling is the lesser of $8,750 and 35% of current sleeve equity;
subsequent appreciation blocks buys rather than forcing sales. A partial
universe remains labeled partial. Only a candidate corroborated by the
dated NasdaqTrader archive, native asset, history and earnings can enter.
Flat gross with fee attribution pending can satisfy the new mechanical gate
only after verified native protection, terminal exit and cash/inventory
reconciliation. Risk calculations retain conservative cost holds, while
actual net remains null. Public schedule and stress costs are estimates.
Existing grants retain the terms originally committed.

The action authorizes the one-share AAPL mechanical procedure, then
qualified swing entries only after verified protection, exit and fee
reconciliation. Market fallback is off. The $25,000 logical sleeve,
$125 per-trade and $500 aggregate risk limits apply. The host and Podman
must remain running. If startup fails after commit, inspect the receipt and
worker state rather than repeating activation.

Use `--scope mechanical` instead for only the one-share broker test.
A mechanical grant is never upgraded in place.

**Pause entries.** `python3 -m scripts.alt_mom_admin pause-entries` disables
the current grant for new entries. Keep the worker up: only already claimed
positions and their original protective and timed-exit terms remain eligible.
Existing working buys can still fill pending cancellation. Restart does not
undo the pause; a new entry grant needs a new explicit admin action.

**Emergency stop.** Run `python3 -m scripts.alt_mom_admin stop-paper`; the
existing owner-protected `POST /api/v1/controls/freeze` is also available
on the desk API. The freeze advances the generation even if already
frozen. Do not reopen it, reset the sleeve, or start a replacement probe.
For open exposure, reconcile broker protection and the attributed
stop-recovery state. Stopping Podman alone does not revoke a grant.

**Service keys.** In the private deployment-admin environment use
`python -m scripts.paper_credentials --dir "$READERS" issue-read --native
"$NATIVE" --scope status --days 7 --deliver-to "$DELIVERY"`; `READERS` is
the host profile's `readers` directory, `NATIVE` is the verified UUID, and
`DELIVERY` a new 0600 file in the caller's private directory outside the
mount. Repeat `--scope` only for the required reads. Hand the file to the
trusted service via its secret store. Rotate by issuing a replacement,
switching the caller, then using `python -m scripts.paper_credentials
--dir "$READERS" revoke-read "$OLD_ID"`. Revocation applies on the next
request, without restarting. Never put token values on command lines,
in access logs, shell history, browser JavaScript or version control.

## Versioned first regular-session quote (AR-001/002/003/004)

On a release supporting `--entry-time`, the administrator explicitly selects
`activate-paper --scope mechanical --entry-time 09:30` for the AAPL procedure.
A separate `activate-paper --scope swing --entry-time 09:30` grant requires
broker proof from the 09:30 mechanical scope before swing entries. Pause the
previous grant before issuing another. Existing one-attempt and sleeve-history
fences still apply. Omitting the timing flag retains 09:45. Never infer the
new time from the installation, restart, or presence of broker credentials.

`ALT_MOM_PAPER_RTH_0930_V1` is a one-minute handoff window, not an auction or
a guaranteed fill. Confirmed regular-session clock and quote timestamps must
both be at/after 09:30; cease new submissions at 09:31. Existing orders can
fill later. The prior-close signal decision and all price/risk thresholds are
unchanged. Wider opening spreads can skip a trade that passes at 09:45; a
later price above the cap can yield the reverse. Evaluate performance on paired
prospective quote/size and execution observations for genuine signals, retaining
skips in both cohorts. An empty ranking gives no evidence of a return difference.

## One advance approval for the 2026-11-24 mechanical trial

The local owner Run action `python3 -m scripts.alt_mom_admin approve-nov24-mechanical`
commits a conditional grant and starts the worker **in advance**. Its only entry is
one AAPL share on the pinned Paper account, in 09:30:00–09:30:59 ET on Nov 24,
using the prior close × 1.005 cap, fresh regular quote, existing ATR/spread/risk
checks, native bracket and one durable claim. No market fallback. No swing scope.
The image, original freeze generation and session are part of the immutable terms.

The worker claims one preflight during 09:25:00–09:25:59 ET and records GO/NO_GO.
Absent evidence, lost subscription generation, a restart after GO, a missed window,
changed binding, pause or freeze blocks entry. Existing orders can fill later;
expiry at 09:31 preserves only attributable cancel/protect/exit/reconcile authority.
No operator pause is needed. The Mac and Podman must remain awake and connected.
Read-only reports at 09:32, 10:02 and 16:05 do not place, retry or cancel orders.
The approval action must be performed by the owner; install and scheduler startup
alone do not create a grant. A failed startup after a committed grant requires
inspection, not repeating approval. An unconsumed grant cannot roll to another date.
