# ALT-MOM-01 Trading Strategy

**Version:** 1.0.0 · **Status:** Paper trading only · **Asset class:** US-listed common stocks

---

## What It Is

ALT-MOM-01 is a momentum breakout strategy. The idea is straightforward: stocks that have recently outperformed the market, are in confirmed uptrends, and are breaking to new highs on strong volume tend to continue rising in the short term. The strategy finds these stocks systematically after the market close, enters a single bracket order the next morning, and holds until the target is hit, the stop is triggered, or fifteen trading sessions have passed.

It does not predict which direction the market will move. It does not use leverage, does not short, and does not trade options. Every decision — which stock to buy, at what price, with what stop, and when to exit — is determined by fixed arithmetic rules applied to the same historical data everyone can observe.

---

## The Daily Cycle

**After the regular close:** A capture job collects the day's market data (prices, volumes, earnings calendar, security listings). The strategy scanner runs 15 minutes after the close, evaluating every eligible stock against eight criteria described below. Stocks that pass all eight are ranked by relative strength and stored as the day's candidate list. An empty list is a valid result.

**At 09:45 ET the next morning:** The execution worker checks whether the top-ranked candidate still qualifies — earnings must still be safe, the market must be open, and a live quote must confirm the entry price is achievable. If everything checks out, it places a bracket buy order: a limit buy at the computed entry price, a GTC stop-loss, and a GTC profit target. The order is canceled if unfilled by 10:00 ET.

**While the position is open:** The bracket order manages itself. The only worker action is to verify that the native target and stop orders are actually working in the broker account. If protection cannot be confirmed, the position is flagged as an incident.

**Exit:** Whichever happens first — the target order fills, the stop order fills, the stock announces earnings within the next session window, or the fifteenth trading session ends (measured from the entry day). Timed exits start 15 minutes before the session close and must complete before the final 5 minutes.

---

## The Eight Screening Criteria

Each criterion has a specific purpose. A stock must pass all eight to be considered.

### 1. Price ≥ $20
**Why:** Stocks below $20 have wide percentage spreads, are harder to execute cleanly, and are often subject to manipulation. The $20 floor selects for established, tradeable securities.

### 2. Average daily dollar volume ≥ $20 million (20-day)
**Why:** Liquidity. The strategy needs to be able to enter and exit without moving the market. At $20M ADV, a typical $1,000–$5,000 position is a rounding error in daily volume. Computed as: `mean(close × volume) over last 20 days ≥ $20,000,000`.

### 3. Price above both the 50-day and 200-day simple moving averages (Trend alignment)
**Why:** This is the basic test for an uptrend. The 50-day SMA captures intermediate momentum; the 200-day captures the long-term trend. Requiring `close > SMA50 > SMA200` means the stock must be in an uptrend on both timeframes simultaneously. A stock below either average is in a weakening or broken trend.

### 4. The 200-day moving average is rising (SMA direction)
**Why:** A rising 200-day SMA means the long-term trend is accelerating upward, not just holding its level. The strategy checks this by comparing the current 200-day SMA to the 200-day SMA from 20 sessions ago (using days -220 to -20 for the prior period). A flat or declining 200-day SMA, even if the stock is above it, signals a stalling trend.

### 5. Relative strength ≥ 5% above SPY over the past 126 trading sessions (~6 months)
**Why:** This is the most important filter. The strategy wants stocks that have been genuinely strong — not just rising with the market, but *outperforming* it. The 126-session window captures about six months of performance, long enough to identify sustained leadership but short enough to remain relevant. Computed as: `close / close[–126] – SPY.close / SPY.close[–126] ≥ 0.05`.

### 6. Price within 15% of its 52-week high (Near high)
**Why:** Stocks near their highs are in a position of strength. A stock 40% below its high is in a downtrend or recovery — not the kind of momentum this strategy targets. The 85% threshold selects stocks that have maintained most of their recent gains: `close ≥ 0.85 × max(high, last 252 sessions)`.

### 7. Today's close above the prior 20-session high by at least 0.1% (Breakout)
**Why:** This is the entry trigger. The strategy doesn't buy stocks that are merely strong — it buys them when they break to new highs, which signals that buyers have absorbed available supply. The 0.1% buffer prevents buying on a hair-thin breakout that could easily reverse: `close > max(high, sessions –21 to –1) × 1.001`.

### 8. Today's volume ≥ 1.25× the prior 20-session average volume (Volume confirmation)
**Why:** A breakout on average volume could be noise. A breakout on 25% above-average volume indicates institutional participation — large buyers are actively accumulating. This confirmation reduces false breakouts: `volume[0] ≥ 1.25 × mean(volume[–21:–1])`.

---

## The Regime Filter

Before evaluating any individual stocks, the strategy checks whether SPY (the S&P 500 ETF) is above its own 200-day moving average. If SPY is below its 200-day SMA, **all stocks are excluded** regardless of their individual scores.

**Why:** Momentum strategies fail in bear markets. When the broad market is in a confirmed downtrend, buying individual breakouts is fighting the tape. The regime filter is a binary on/off switch: when the market environment is unfavorable, the strategy sits out entirely. An empty candidate list on a given session may mean the filter is off, not that there are no good stocks.

---

## Earnings Safety

Any stock scheduled to report earnings within the next **7 trading sessions** is excluded. If earnings coverage is unknown or incomplete for that window, the stock is also excluded.

**Why:** Earnings announcements are binary events that can move a stock 10–20% in either direction overnight, regardless of technical setup. No amount of momentum analysis can predict the fundamental surprise. The 7-session exclusion window ensures the strategy only holds stocks through quiet periods, not into binary risk events.

---

## Ranking

Stocks that pass all filters are ranked by their 126-session excess return over SPY (highest first). Ties break alphabetically by ticker. The top-ranked stock is the entry candidate.

**Why relative strength:** Among momentum stocks, the strongest recent performers tend to have the most institutional support and the clearest trend. Ranking by this metric selects the leadership within the momentum universe.

---

## Entry Mechanics

### Timing

The entry window is exactly **09:45:00 ET** on the next trading session. The bracket order must be placed within approximately one minute of the open. If unfilled by **10:00 ET**, the entry is canceled.

**Why 09:45, not the open:** The first 15 minutes of trading are noisy — overnight gap absorption, automatic order routing, and retail market orders create erratic price action. Waiting until 09:45 allows the opening print to settle.

### Entry Price

The buy limit is set at or below `close × 1.005`, rounded down to the stock's tick increment. At entry time, the actual ask must still be at or below this limit — the strategy does not chase the price up.

The bid-ask spread must be ≤ 0.15% of the mid-price. A wide spread indicates poor liquidity or high uncertainty at that moment.

### Stop Distance and Target

Stop and target prices use **Wilder's 14-period Average True Range (ATR)** — a volatility measure that accounts for overnight gaps. The stop is placed at **2× ATR below the limit price**, rounded up to the nearest tick. The target is placed at **2× ATR above** (a 2:1 reward-to-risk ratio).

The stop distance must fall within a **3–8% band** relative to the entry price. If ATR would put the stop tighter than 3% (the stock is too calm) or wider than 8% (the stock is too volatile), the entry is skipped.

**Why ATR-based stops:** A fixed-percentage stop ignores how much a stock normally moves. A stock that fluctuates 2% daily needs a wider stop than one that fluctuates 0.5%. ATR-based stops are calibrated to each stock's normal volatility, reducing noise-driven stop-outs.

**Why 2:1 reward-to-risk:** At 2:1, the strategy wins money even with a 34% win rate. With typical momentum win rates of 40–55%, a 2:1 target provides positive expected value over time.

---

## Position Sizing

Five constraints are computed simultaneously, and **the smallest result determines the position size**.

| Constraint | Formula | Purpose |
|-----------|---------|---------|
| **Per-trade risk** | `0.5% × equity ÷ stop_distance` | Limit the loss if the stop is hit |
| **Position size cap** | `20% × equity ÷ limit_price` | No single stock dominates the account |
| **Available cash** | `(cash − fees) ÷ limit_price` | Cannot spend more than what's settled |
| **Sector concentration** | `(35% × equity − sector_exposure) ÷ limit_price` | Diversify across sectors |
| **Portfolio heat** | `(2% × equity − open_risk) ÷ stop_distance` | Limit total downside risk across all positions |

If any constraint yields zero shares, no entry is made.

### Current pilot limits

The live paper pilot runs with conservatively smaller caps to validate the execution machinery before scaling:

| Limit | Pilot value | Theoretical design |
|-------|-------------|-------------------|
| Max position notional | $1,000 | $5,000 |
| Max risk per trade | $10 | $125 |
| Max portfolio risk | — | $500 |
| Max simultaneous positions | 1 | 5 |
| Entries per session | 1 | — |
| Daily realized loss limit | −$25 | — |

---

## Protection

The bracket order places a **GTC (good-till-canceled) target limit** and a **GTC stop-market** simultaneously with the entry. These execute autonomously at the broker without further worker action.

The worker verifies after each fill that the actual native stop and target orders are working in the broker account. If protection cannot be corroborated — for example, if orders are missing, the wrong size, or in an unexpected state — the position is flagged as an incident and new entries are blocked until the situation is resolved.

A held child order or partial fill is not considered confirmed protection. The worker requires both legs to be active, covering the full owned quantity.

---

## Exit Conditions

| Exit type | Trigger | Notes |
|-----------|---------|-------|
| **Target** | Broker target order fills | GTC; fires automatically |
| **Stop** | Broker stop order fills | GTC; fires automatically; not guaranteed at stop price on gaps |
| **Earnings** | Earnings scheduled within next session | Worker cancels target+stop and places closing sell |
| **Session 15** | 15th trading session since entry | Entry day counts as session 1 |

**Session-15 timed exit mechanics:** The exit window opens 15 minutes before the regular session close. The worker cancels any active target/stop orders and replaces them with an IOC (immediate-or-cancel) limit sell at approximately the current bid. If the IOC does not fill, one recovery OCO (target+stop) may be placed. All new closing activity must be initiated by 5 minutes before close.

**Why session 15:** Momentum tends to persist over weeks, not indefinitely. A fixed 15-session horizon captures the typical duration of a momentum move while ensuring the strategy exits before the next earnings cycle (most stocks report quarterly, 63 sessions apart). It also forces regular P&L realization rather than allowing positions to drift.

---

## Risk Management

### Daily loss pause
If the account loses ≥ 2% in a single session, no new entries are permitted for the remainder of that day. The pause resets at the next session open.

### Drawdown latch (8% from peak)
If account equity falls 8% below its historical peak, all new entries are permanently blocked until the operator explicitly re-authorizes. Unlike the daily pause, this latch is **sticky** — it does not clear when equity recovers. The 8% threshold represents a meaningful strategy underperformance that warrants human review.

### No AMZN, no AAPL
Both are explicitly excluded from swing entries regardless of their scores. AAPL is used for the mechanical proof-of-execution procedure; AMZN may be held as a legacy position in the pilot account.

---

## What the Strategy Does Not Do

- **No live trading.** Paper-only. Alpaca Paper API only.
- **No leverage.** Long equity only, fully cash-funded.
- **No short selling.**
- **No intraday entry.** One entry attempt per session, at 09:45 ET only.
- **No averaging down.** A position is sized once at entry. No adds.
- **No stop adjustment.** The stop price is fixed at entry. No trailing.
- **No fundamental analysis.** Earnings calendars are used only to avoid earnings dates, not to form a view on the company.
- **No model or AI input.** Every decision is determined by fixed arithmetic applied to price, volume, and calendar data. The same inputs always produce the same output.

---

## Numbers at a Glance

| Parameter | Value | Source |
|-----------|-------|--------|
| Minimum stock price | $20 | CONFIG |
| Minimum ADV | $20M | CONFIG |
| Trend: price above | SMA50 and SMA200 | CONFIG |
| RS lookback | 126 sessions (~6 months) | CONFIG |
| RS threshold | +5% above SPY | CONFIG |
| Near high threshold | 85% of 52-week high | CONFIG |
| Breakout buffer | 0.1% above 20-day high | CONFIG |
| Volume surge | ≥1.25× 20-day average | CONFIG |
| Earnings exclusion window | 7 sessions | CONFIG |
| Entry time | 09:45 ET | CONFIG |
| Entry cancel time | 10:00 ET | CONFIG |
| Max spread at entry | 0.15% of mid | CONFIG |
| ATR type | Wilder 14-period | CONFIG |
| Stop distance | 2× ATR (3–8% band) | CONFIG |
| Target | 2× ATR above limit (2:1 R:R) | CONFIG |
| Hold period | 15 sessions | CONFIG |
| Per-trade risk | 0.5% of equity | CONFIG |
| Max position size | 20% of equity | CONFIG |
| Max sector concentration | 35% of equity | CONFIG |
| Max portfolio heat | 2% of equity | CONFIG |
| Daily loss pause | 2% session loss | CONFIG |
| Drawdown latch | 8% from peak | CONFIG |
| Minimum starting equity | $10,000 | CONFIG |

All values above come directly from the SHA256-pinned `CONFIG` bytes in `app/research/alt_mom.py`. They cannot be overridden at runtime.

---

## Implementation

The strategy is split into two independent components:

**Research** (`app/research/alt_mom.py`) — Pure functions. No I/O, no randomness, no wall clock. Given the same historical data, always produces the same output. This is what gets audited and replayed.

**Execution** (`app/services/standing_swing.py`, `app/momentum_worker.py`) — Reads the research output, checks live broker state, places orders with pre-write safety fences and crash-safe two-phase commits. Completely separate from the research logic; could use a different strategy's research output without changing the execution infrastructure.
