# Stop-loss handling (ALT-ORB-01, Alpaca Paper)

How a position is protected from the moment it is bought until it is flat, and what the
code does when the broker does not behave as expected. Every rule here is pinned by a
test (`tests/test_stop_protection.py`, `tests/test_breakeven_replace.py`,
`tests/surface/test_trading_correctness.py`, `tests/surface/test_orb_e2e.py`).

## The rule

Every share the strategy owns has exactly one live stop at the broker, from the fill
until the position is flat. The only exception is the end-of-day handover, where the
stop is cancelled and the market exit is sent. That gap is seconds long and is verified.
"Exactly one" matters in both directions: no stop leaves the position unprotected, and
two stops can sell the same shares twice, which opens a short.

## Lifecycle

1. **Stop level.**
   - The stop is the opening-range low (`stop_at_or_low`).
   - It is rounded **down** to the tick: 0.01 at $1 and above, 0.0001 below. Rounding
     down is the safe direction; the stop is never above the market.
   - Zero or missing values are rejected before any order is sent.
   - The strategy is long-only.
2. **Entry = OTO order.** The breakout entry is a limit order with a stop-loss leg. Alpaca
   activates the leg **only when the entry is completely filled**.
3. **Partial fills.**
   - A partially filled entry that is still working leaves the filled shares with an
     *inactive* leg, which means no protection.
   - As soon as reconcile sees that (from a WebSocket fill event or the 30 s poll), it
     cancels the unfilled remainder once. Alpaca then cancels the inactive leg with it.
   - Reconcile then places a standalone stop for exactly the shares held, within
     seconds of the cancel.
   - It never places a standalone stop next to a pending leg: if the entry later
     completed, both would cover the same shares.
4. **Protected.**
   - Once the entry is complete and a stop is working, the position is PROTECTED (in
     the database and in memory).
   - Reconcile runs on every order event and every 30 s, comparing the position's own
     broker fills (bought − sold) against the working stop.
   - A stop that the broker cancelled, rejected or expired is re-placed.
   - A stop that under-covers the shares is cancelled and reissued for the shares still
     owned. Shares the old stop sold during the cancel window are subtracted, and the
     count is capped at the holding.
   - If a stop cannot be placed, the position is closed (see Emergency close).
5. **Breakeven — off live.**
   - Current behaviour: the stop stays at the opening-range low until the stop fills or
     the end-of-day exit. `RULE_MANIFEST["breakeven_at_r"]` is `None`, so
     `_check_and_move_breakeven` (`app/orb_stops.py`) returns before doing anything. This
     matches the validated backtest (production preset `breakeven_at_r=None`).
   - Enabling it: set `RULE_MANIFEST["breakeven_at_r"]` (`app/research/alt_orb.py`) to an
     R multiple, e.g. `Decimal("1.0")`. Do that only on backtest evidence. The experiment
     loop tests `breakeven_at_r` (`backtest/experiment_catalog/`), and a PROMOTABLE
     result becomes a PR that edits that manifest row (`PROMOTION_MAP`). It is never
     merged automatically. The manifest digest changes, so deploy between sessions.
   - When enabled: at +`breakeven_at_r` R, measured on the bid against the actual average
     fill and the actual stop, the stop is moved to the entry price with a single atomic
     broker-side replace (PATCH).
   - There is never a moment with no stop: a rejected replace leaves the original stop.
   - The new level is rounded **up**, so it is never below entry, and the stop never
     moves in the loss direction.
   - Transient errors (408/429) are retried; other rejections stop retrying for that
     position.
   - No breakeven move happens once the end-of-day exit owns the position.
6. **Stop fill.**
   - The position closes exactly once (the `was_first_close` guard), P&L is booked once,
     and the reservation is released.
   - Any surviving stop/target is cancelled on every close path, following replace
     chains.
   - On a partial stop fill, the rest stays protected by the same stop.
7. **End of day (close − 15 min; early closes come from the broker calendar).**
   1. Cancel the stop and wait until it is terminal. A stop replaced mid-cancel is chased
      to its replacement.
   2. Re-check the holding.
   3. Market-sell `min(held, what this position still owns per its fills)`. The sell
      never exceeds the position's own shares, so unrelated shares of the same symbol are
      never sold.
   4. Exit client ids are per attempt: a live exit is deduplicated by the broker, and a
      rejected or cancelled one gets a fresh id. A fixed id could never be resubmitted.
   5. **Verify flat:** every 45 s until close − 2 min, re-check the broker and re-run the
      liquidation for anything still held. Anything still held at the deadline is a
      CRITICAL alert, because after the close a market order only queues for the next
      open, and the day stop no longer exists.
8. **After the close.** Residual strategy shares get an exit queued for the next open,
   plus an alert.

## When something goes wrong

| Situation | Behaviour |
|---|---|
| Entry accepted but the response was lost | RECOVERING. The order is found by its deterministic client id and its legs are adopted. |
| Stop rejected: insufficient qty (the old stop still holds the shares) | Bounded retries, then emergency close. |
| Symbol halted | Stops do not trigger in a halt. Emergency close waits (bounded) for the halt to lift. |
| Emergency close | Cancels confirmed terminal first. A refused close counts as a failure and is retried (3×). Only the position's own shares are sold when the account holds more. A CRITICAL alert fires if all attempts fail. |
| Worker crash / restart | Session restored from the DB. Existing broker stops are adopted, not duplicated. Vanished stops are re-placed. |
| Two workers | Impossible: the worker holds a Postgres advisory lock and stops trading if it loses it. |
| Leftover shares from a prior session | Closed at the next startup if the account is dedicated (`ALTOGUARDA_ORB_ACCOUNT_DEDICATED=true`, the default). On a shared account they are alerted, never sold. Shorts are always covered, because the strategy is long-only. |

Alerts go to `vault_alert_webhook_url` (see `ops/DEPLOYMENT.md` in rrbanda/alt-infra).

## Risk controls and entry safety (2026-12-16 audit)

| Failure mode | Behaviour |
|---|---|
| Broker position data unavailable | Realized P&L is still checked against the daily loss limit. If unrealized P&L is older than 60 s, new entries are blocked (`RISK_DATA_STALE`) until data flows again. |
| Risk monitor itself failing | After 3 consecutive failed ticks, new entries are blocked (`RISK_MONITOR_FAILING`). Cleared on the next good tick. Alert `risk_degraded`. |
| Malformed `ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD` | The worker refuses to start. `NONE` disables the limit explicitly. |
| `orb_controls` row missing | New entries are blocked (`KILL_SWITCH_ROW_MISSING`). Open positions are still managed. |
| Kill switch, flatten, halt or window close while an entry is in flight | A last gate runs right before the broker call and aborts the entry (row CANCELED, reservation released). |
| Worker lock lost | The process is fenced: no entry reaches the broker, even from tasks already past their checks. |
| Flatten exit fails | The position returns to PROTECTED, so reconcile re-places the stop. The flatten loop retries every 45 s until the account is flat. Alert `session_flatten`. |
| Missing fill price at close | P&L is booked from conservative prices (planned entry, protective stop), never 0. |
| Halt resume message missed | A fresh trade print clears the halt (re-checked every 30 s while an emergency close waits). |
| Price above the limit at submit ("retest") | The order rests at OR high + buffer for 600 s waiting for a pullback. It never chases the last print. |
| ETF market orders | Sized and reserved at `max(limit, last + buffer)`, the worst plausible fill. |
| Cash | Broker cash drops only on fills, so the unfilled notional of every working entry is deducted before sizing. |
| TTL cancel lost (429, network, crashed task) | `cancel_order` retries 429/5xx. A 60 s sweep cancels any zero-fill entry still working past 660 s and closes dead rows. |
| Restart with a RESERVED row and the broker unreachable | The symbol is blocked (no second entry) and the lookup retries in the background. EOD asks the broker before cancelling a RESERVED row. |
| Opening range | REST 1-minute bars are authoritative. The stream accumulator, which starts at the first trade it sees, is a fallback only. |
| Prior-session row flat by its own fills (e.g. RESERVED after a crash) | Startup cleanup closes the row (CANCELED if it never filled) and releases its reservation. It never sells shares of the symbol held for another reason. |

## Decision: gap-through-stop risk (no extra sizing reserve)

A stop-market order guarantees the exit but not the price. A gap or halt reopen can fill below the stop, so a single trade can lose more than its 0.25% risk budget. Live sizing deliberately does **not** add an ATR-based gap reserve:

- **The backtest already prices it in.** `backtest/fills.py` fills stops at `min(stop, bar open) − slippage`. Live sizing reads the same constants (`orb_portfolio`, `COST_RESERVE_PER_SHARE = $0.01` = one exit tick). Adding a reserve live would make live sizing differ from the validated backtest without evidence that it helps.
- **The tail is bounded structurally, not by sizing:**
  - `MAX_SYMBOL_NOTIONAL = 10%` of equity caps any one name. Even a 20% gap through the stop costs at most about 2% of equity.
  - The daily loss limit (realized + unrealized, checked every 15 s, fail-closed) flattens the session.
  - `MAX_PORTFOLIO_RISK = 2%` caps the aggregate planned risk.
- **Revisit only with evidence.** If live stop fills show average slippage beyond one tick (compare the `orb_commands` STOP price with the fill price), raise `COST_RESERVE_PER_SHARE` in `orb_portfolio`. That changes the backtest identically, so the two stay comparable.

## Verifying broker semantics

The order-path tests mock Alpaca as its documentation describes. `scripts/broker_semantics_check.py` checks that documentation against the real paper broker:
- It needs `--i-understand-this-places-paper-orders`.
- It refuses a non-paper URL, a closed market, a symbol the account already holds, or a symbol with open orders.
- It trades one share and always cleans up.

Run it during regular hours with a liquid symbol ORB is not trading, before a release that changes order handling.
