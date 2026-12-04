# ADR-004: Interactive Brokers Integration Architecture

**Status:** Planned (not activated)
**Date:** 2026-12-04
**Context:** Future live trading path via Interactive Brokers

## Decision

Use `ib_insync` (asyncio wrapper for IB's TWS API) as the IB broker adapter, implementing the existing `Executor` protocol so the strategy code (`orb_worker.py`) requires zero changes to switch from paper Alpaca to live IB.

## Context

Alpaca paper trading is authorized and working. When live trading authorization is granted, the system needs an IB adapter because:
1. Alpaca live has lower buying power limits and no IB-level direct market access
2. IB provides better execution quality for ORB strategies (SMART routing, direct exchange access)
3. IB is the institutional standard for systematic strategies

## Chosen Architecture

**Single adapter swap**: `IBKRExecutor` implements the same `Executor` interface as `AlpacaExecutor`. In `run_session()`, pass `IBKRExecutor()` instead of `AlpacaExecutor()`. No other code changes.

```python
# Paper (current):
async with AlpacaExecutor() as executor:
    await run_session(today)

# Live IB (future):
async with IBKRExecutor(host="ibkr-gateway", port=7497, client_id=1) as executor:
    await run_session(today)
```

**Connection model**: IB requires a persistent TCP connection to TWS or IB Gateway. `ib_insync.IB.connectAsync()` establishes the connection; it must stay open throughout the session. `IBKRExecutor.__aenter__/__aexit__` manage the lifecycle.

**Order ID mapping**: IB uses integer `orderId` internally; we map to our deterministic SHA-256 `client_order_id` via an in-memory dict stored on the executor. This mapping is the main implementation complexity.

**Bracket orders**: Unlike Alpaca's single `order_class=bracket` request, IB requires three linked orders (parent entry + stop-loss child + take-profit child) submitted via `ib_insync.bracketOrder()`. The parent's `orderId` links the children.

**Historical data pacing**: IB enforces pacing limits (≤ 60 historical data requests per 10 minutes). The universe-building phase must batch requests and add delays. The `get_bars()` implementation needs an internal rate limiter.

## Consequences

**Positive:**
- Zero strategy code changes to go live
- IB provides direct market access and better execution
- `ib_insync` is asyncio-native (no threading complexity)

**Negative:**
- TWS/Gateway must be running 24/7 (operational burden)
- Integer orderId vs UUID adds mapping complexity and state to persist across restarts
- IB historical data pacing limits slow down universe building
- TWS API changes require ib_insync version pinning

## Activation Prerequisites

1. `pip install ib_insync==0.9.86`
2. Configure `IBKR_GATEWAY_HOST`, `IBKR_GATEWAY_PORT_PAPER` (7498), `IBKR_CLIENT_ID`, `IBKR_ACCOUNT_ID`
3. Live authorization gate: `ALTOGUARDA_LIVE_EXECUTION_ENABLED=true` (separate approval)
4. Full E05 and Q1 authorization (see `app/config.py` validator)
5. Compliance review: PDT rule, wash sale detection, audit trail per FINRA

## References

- ib_insync docs: https://ib-insync.readthedocs.io/
- TWS API reference: https://interactivebrokers.github.io/tws-api/
- IB Gateway (headless TWS): port 7497 live / 7498 paper
