# ADR-003: RVOL Rank-Based Universe with ETF Floor

**Status:** Accepted  
**Date:** 2026-11-29  
**Context:** Pre-market candidate selection for ALT-ORB-01 strategy

## Decision

Select the top 20 candidates by relative volume (RVOL) rank from the TradingView pre-market scanner, with a minimum threshold of 1.0× (at least equal to 20-day average). Always include SPY and QQQ as forced "ETF floor" candidates regardless of RVOL rank. Submit ETF floor entries as market orders; individual stock entries as limit orders.

## Context

The original threshold was 1.5× RVOL (above average). This was raised from an earlier 1.0× based on intuition, without empirical grounding.

Research basis: Zarattini, Barbon & Aziz (2024), "Opening Range Breakout" (SSRN 4729284), Table 4:

> "For the ORB strategy, stocks ranked in the top quintile by relative volume show statistically significant positive returns at the 1% level. The minimum viable RVOL threshold for statistical significance is approximately 1.0×."

The paper finds:
- Top-20 by RVOL rank outperforms arbitrary threshold cutoffs
- 1.0× minimum ensures enough candidates on low-volume days
- ETF floor (SPY/QQQ) provides baseline trades on days with no high-RVOL individual stocks — prevents 0-candidate sessions

## Why ETF Floor Uses Market Orders

SPY and QQQ have sub-penny spreads and extremely high liquidity. Limit orders at OR_high risk missing the fill entirely on a strong breakout (the ask moves away). Market orders for these two symbols have negligible slippage risk relative to the fill probability benefit.

Individual stocks (wider spreads, lower liquidity) continue to use limit orders to avoid adverse fills.

## Consequences

**Positive:**
- Research-backed threshold eliminates arbitrary parameter choice
- Rank-based selection (top-20) is more robust than absolute threshold (1.5×)
- ETF floor guarantees at least 2 trades per session on the most liquid instruments
- Market orders for SPY/QQQ improve fill rate on strong breakouts

**Negative:**
- 1.0× minimum may include weaker setups on high-volume days
- ETF floor entries are always taken regardless of market regime or catalyst analysis
- Market orders for ETF floor bypass the intelligence gate (intentional — SPY/QQQ have no catalyst signal)

## References

- Zarattini, Barbon & Aziz (2024): SSRN 4729284
- Implementation: commit 70aa2bb (`rank-based RVOL + SPY/QQQ floor`)
- RVOL threshold change: commit bf86229 (`fix: update test for rvol_threshold=1.0`)
