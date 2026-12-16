# ADR-001: Bracket Orders Over Separate OCA-Linked Stop+Target

**Status:** Superseded by [ADR-008](ADR-008-hold-to-eod-exit.md) — entries are now OTO (stop leg only, no profit target)  
**Date:** 2026-12-03  
**Context:** ORB entry order management

## Decision

Submit bracket orders (`order_class=bracket`) for all entries instead of placing a separate stop-loss and profit-target as individual OCA-linked orders after fill confirmation.

## Context

The original implementation submitted the entry as a limit order, then on fill placed a separate stop-loss order and a separate profit-target order linked by an OCA group (`oca_type=CANCEL_ON_FILL`). This produced 403 errors because:

1. Alpaca rejected the second OCA member (target) when the stop was already covering all shares — it interpreted this as an over-sell attempt.
2. The stop and target placement required two separate API round-trips after fill confirmation, creating a window where the position was unprotected.

## Chosen Approach

Native bracket orders: `{"order_class": "bracket", "stop_loss": {...}, "take_profit": {...}}` submitted as a single request alongside the entry. Alpaca atomically accepts the entry + stop + target and manages the cancel-on-fill relationship natively.

## Consequences

**Positive:**
- Zero window of unprotected exposure — stop is live from the moment the entry fills
- Eliminates the OCA 403 error entirely
- One API call instead of three; simpler retry logic

**Negative:**
- Bracket leg IDs are only available in the entry response `d["legs"]` — must be extracted and persisted immediately, before the fill event arrives via WebSocket, to prevent `reconcile_position` from placing a duplicate stop
- If the extraction fails, the position can appear unprotected to the monitoring loop even though the broker-side stop is live — handled by checking `orb_commands` for existing STOP commands before placing

## References

- Alpaca bracket order docs: https://docs.alpaca.markets/trading/orders/#bracket-orders
- Bug that led to this: target_submit_failed 403 (commit ee04cca)
