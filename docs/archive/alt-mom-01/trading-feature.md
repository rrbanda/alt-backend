# ALT-MOM-01 Paper trading

ALT-MOM-01 is the backend’s only selectable trading strategy. Selecting it schedules a scan. **Permission to place orders comes from a separate, account-bound Paper grant.** Once the local administrator grants swing scope, the worker can select and manage qualifying stocks without per-order approval. There is no LIVE execution path for this procedure.

This guide describes the versioned Paper timing overlay, OpenAPI `0.27.0`, and database revision `0064`. Implementation and simulated lifecycle tests do not establish that an actual Alpaca Paper trade has completed or that the strategy is profitable. For installation status, inspect the worker, gate generation, grants and broker receipts; an API health check establishes only that the API process is up.

## From close scan to exit

1. **After the regular close:** the capture job collects dated NasdaqTrader listings, Alpaca asset and market observations, and earnings-calendar evidence. The scheduler checks for a due scan 15 minutes after the exchange close. The scanner evaluates the frozen daily momentum-breakout rules: SPY must close above its 200-session average; candidates must meet price, liquidity, trend, relative-strength, breakout and volume tests. Earnings in the next seven exchange sessions, or unknown earnings coverage, exclude a candidate. Qualifiers rank by unrounded 126-session excess return over SPY, then ticker ascending. An empty ranking is valid. Partial coverage stays labeled partial.
2. **At 09:45 ET on the next eligible session:** the swing worker checks its authority, mechanical evidence, original ranking and current sleeve records. Under the verified-subset policy it corroborates each candidate’s common-share identity and tradability, checks earnings, obtains a fresh quote and resolves the price grid and modeled fees. A candidate with insufficient evidence gets zero units; the worker can consider the next original rank. Unknown account state, protection or shared risk capacity blocks new exposure. The entry window closes at 10:00 ET; unfilled orders are canceled.
3. **Entry:** the buy limit is capped at the prior close × 1.005, rounded down to a compatible tick. Spread/mid must be at most 0.15%. The planned stop distance is twice ATR14 and must fit the 3–8% band; the target is two risk units above the limit. Sizing also respects the limits below. The worker commits its order claim before sending the Paper bracket. If acknowledgment is uncertain, it looks up the stable client order ID. It does not issue a replacement buy to find out whether the first one filled. The 10:00 ET cutoff triggers reconciliation and cancellation of working entry remainders.
4. **Protection and exit:** a broker acknowledgment, a held child order or a partial fill is not proof of protection. The worker matches execution activities and owned shares against the actual native target and stop legs. Unknown or insufficient coverage is an incident. Swing exits include target, stop, exit ahead of newly scheduled earnings and the 15th trading session (entry day counts as one). For a timed exit the window starts 15 minutes before the actual session close; routine new closing sells cease five minutes before close. The worker must reconcile cancellation, fills and remaining ownership before selling. A stop order does not guarantee its execution price.

The **one-share AAPL mechanical procedure** is separate. It tests entry, native protection, exit and flat reconciliation on the bound account. A mechanical grant cannot authorize swing entries. Under the new admin swing policy, verified protection followed by terminal, cash-reconciled flat holdings and corroborated gross P&L can satisfy the mechanical prerequisite while final fees are pending. `NO_FILL`, an accepted order or a still-protected open position does not satisfy it.

## Risk and accounting

The `$25,000` sleeve is a logical allocation within the existing account. It does not add broker cash. The worker checks reconciled cash, buying power, outstanding commitments, marked positions and the sleeve’s loss history. External holdings are not strategy P&L or free slots to trade the same asset; AMZN is explicitly excluded from swing entries.

The strategy has three distinct limit sets. The **design limits** (from `validation_gate.LIMITS`) define the theoretical maximum. The **verified-subset caps** (from `free_paper` aggregate policy) further constrain the aggregate exposure. The **pilot caps** (from `auto_ranked_pilot.CAPS`) are the actual values in use while the system is under validation.

| Constraint | Design limits | Pilot caps (current) |
|---|---|---|
| Position size | $5,000 per position | $1,000 per position |
| Planned stop risk per trade | $125 | $10 |
| Aggregate sleeve risk | $500 total | — (daily loss limit applies) |
| Simultaneous positions | 5 slots | 1 slot |
| Entries per session | — | 1 |
| Aggregate stock exposure | Lesser of $8,750 and 35% of sleeve equity | Within $1,000 position cap |
| Daily realized loss limit | 2% of equity (pause, session-scoped) | $25 (pilot-specific hard cutoff) |
| Drawdown latch | 8% from peak (latched until reauthorized) | Same |
| Margin / short selling | Not permitted | Not permitted |

The 0.5% per-trade and 2% aggregate equity limits (from the strategy's sizing formula) apply under the design limits and are further constrained by the pilot caps. Appreciation alone does not force a sale. AMZN and AAPL are explicitly excluded from swing entries.

The fee reserve uses the pinned public Alpaca schedule, a stressed sell price and a modeled routing commission. It is not a verified account rate or a maximum fee. The performance read separates `realizedGrossUsd`, `estimatedCostAdjustedUsd` (gross less the plan’s reserve), and `realizedNetUsd`. Final net and `feeEvidenceRef` remain null when complete attributable costs are unavailable. An account-level fee posting is not automatically attributable to an individual trade.

## Authority, pause and emergency stop

**Automated startup (container stack):** When `GRANT_AUTO_ISSUE=true` is set in the operator's private environment file, the `startup-grant` service issues the grant automatically at stack startup. `GRANT_TRADING_ENABLED=true` enables new entries; changing this value and restarting the stack (or writing to the approval volume) takes effect within 2 seconds. See the [container stack guide](production-podman.md) for the full configuration.

**Manual activation:** The local admin command `python3 -m scripts.alt_mom_admin activate-paper` requires an explicit `--scope mechanical` or `--scope swing`. **Running it authorizes Paper trading:** the control process commits the grant, then starts the dedicated worker. Broker credentials, a scanner selection, a service read key and an ordinary restart cannot create a grant. Local admin grants last until stopped; existing seven-day grants retain their original expiry. See the [operator runbook](headless-standing.md) for the account binding and command procedure.

| Operator action | What happens to existing exposure |
|---|---|
| `pause-entries` | Disables new entries for the current grant. Keep the worker running so it can manage positions under their original exit terms. An already working buy may still fill. |
| `stop-paper` | Freezes the installation and advances its gate generation, even if the gate already reads `FROZEN`. Subsequent standing order handoffs are blocked. This does not liquidate positions or cancel broker-held protection; verify remaining orders and holdings at Alpaca. |

The local standing profile is pinned to the **original frozen gate at generation zero**. `FROZEN` alone does not tell a client whether there is an effective grant; an operator should not reopen the gate to enable the profile. For swing incidents, the [executor stop interlock](executor-stop.md) records a durable local latch, commits the critical alert separately and requests a stop-only database operation. A failed freeze transaction cannot roll back the independently committed alert.

## Read the evidence

Paths below include the `/api/v1` prefix. Use the listener’s `/openapi.json` for request schemas, query parameters and authentication. See the [API-first client guide](api-first-client.md) for examples.

| Listener | Operation | What it establishes |
|---|---|---|
| Desk `:18849` | `GET /api/v1/strategies` | Strategy discovery. The catalog’s `RESEARCH_ONLY` label is not a runtime grant. |
| Desk | `GET` or `PUT /api/v1/trading/accounts/{account_id}/strategy` | Read or change scheduled scan selection. A PUT does not authorize an order. |
| Desk | `GET` or `POST /api/v1/trading/scans` | List scan runs or request a scan. Inspect session, coverage and matched count. |
| Desk | `GET /api/v1/trading/watchlist` and `GET /api/v1/trading/watchlist/{signal_id}/evidence` | Read published selections and signal evidence for `accountId`. A signal is not an executable order. |
| Desk | `GET /api/v1/trading/accounts/{account_id}/ranked-openings` | Recent opening decisions and trade observations (up to 30 openings and 150 positions). |
| Desk | `GET /api/v1/controls/trading` | Full autonomous trading system status: grant active, trading approved, drawdown latch state, unresolved alerts, open positions, and current config flags. |
| Desk | `POST /api/v1/controls/trading/enable` | Set `trading_approved=true` in the DB; new entries resume within 2 seconds (next wake pulse). Does not modify the grant. |
| Desk | `POST /api/v1/controls/trading/disable` | Set `trading_approved=false`; no new entries while existing positions continue to be managed under their original exit terms. |
| Desk | `GET /api/v1/audit/events` and `GET /api/v1/audit/verification` | Read up to 100 scoped audit events or verify a sequence range. Only events recorded in the audit chain are covered by its hash verification. Order claims, native observations and incident-stop receipts also have separate records. |
| Paper reader `:18851` | `GET /api/v1/paper-service/{view}` | A scoped `X-API-Key` permits specific views: `status`, `positions`, `orders`, `fills`, `reconciliation`, `performance`. `orders` means open broker orders; `positions` is account-wide; `performance` includes only attributed swing trades. |

A successful empty response differs from a failed broker read. A read timeout, authentication error or account-binding mismatch is not evidence of zero positions, zero orders or zero fees. Historical ticket reads are not the ALT-MOM swing authorization or execution interface.

## Implementation and verification

For a plain-language explanation of the strategy's screening logic, entry math, position sizing formula, and exit mechanics, see [alt-mom-01-strategy.md](alt-mom-01-strategy.md). This guide focuses on operational setup and evidence verification.

| Responsibility | Source |
|---|---|
| Capture, schedule and evaluate the close | [Capture job](../scripts/capture_momentum_session.py), [scheduler](../app/strategy_worker.py), [frozen rules](../app/research/alt_mom.py) |
| Bind the owner grant and verify mechanical proof | [Admin control](../scripts/paper_admin.py), [grant and proof checks](../app/services/standing_grant.py) |
| Run the mechanical procedure and coordinate swing evaluation | [Dedicated worker](../app/validation_worker.py), [mechanical probe](../app/services/standing_probe.py), [exit recovery](../app/services/validation_exit_recovery.py) |
| Resolve candidate evidence, reserve capacity and size entries | [Verified-subset policy](../app/services/free_paper.py), [sleeve accounting](../app/services/standing_sleeve.py), [ranked opening](../app/services/standing_swing.py) |
| Dispatch and reconcile each swing position | [Position cycle](../app/momentum_worker.py), [lifecycle rules](../app/services/momentum_lifecycle.py), [Paper broker adapter](../app/brokers/momentum_session.py) |

Follow [Running tests](../README.md#running-tests) to set up disposable PostgreSQL. For focused verification, run:

```bash
python -m pytest -q tests/tickets/test_local_admin_paper.py tests/tickets/test_standing_swing.py tests/tickets/test_free_paper.py tests/tickets/test_incident_stop.py tests/research/test_momentum_bracket_portfolio.py
```

These tests exercise authorization, ranking and exposure limits, simulated fills, restart recovery, protective exits, fee handling and incident persistence. Evidence of an actual Paper lifecycle requires broker-issued entry and exit fills, verified protective orders, flat holdings and reconciled cash. A passing test, an `UP` response or a scan result cannot substitute for those records.
