"""ALT-ORB-01 historical replay — chronological, no lookahead, shared cash across concurrent positions.

Data source: Alpaca IEX or SIP historical minute bars via REST.
Results are BAR_MODELED — not actual fills. Label explicitly.
No survivorship bias caveat: Alpaca point-in-time data may include delisted symbols.

IMPORTANT: Never claim these results are equivalent to actual broker fills.
           Bar-modeled results use next-bar open as a conservative fill proxy.
           Spread, partial fills, halts, and market impact are not fully modelled.
"""

import asyncio
import logging
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from app.research import alt_orb
from app.research.alt_orb import (
    tick_round_down,
)
from app.research.orb_portfolio import (
    COST_RESERVE_PER_SHARE,
    AllocationResult,
    allocate,
    effective_equity,
)

ET = ZoneInfo("America/New_York")
logger = logging.getLogger(__name__)

RESULTS_LABEL = "BAR_MODELED"  # never claim these are actual fills
_ALPACA_DATA_BASE = "https://data.alpaca.markets/v2"


# ── Data structures ──────────────────────────────────────────────────────────


@dataclass
class SimPosition:
    symbol: str
    entry_price: Decimal
    stop_price: Decimal
    quantity: int
    planned_risk_usd: Decimal
    entry_time: datetime
    exit_price: Decimal | None = None
    exit_time: datetime | None = None
    exit_reason: str | None = None  # STOP | EOD | OPEN_AT_CLOSE | INSUFFICIENT_DATA
    pnl_gross: Decimal | None = None
    pnl_net: Decimal | None = None  # after cost estimates


@dataclass
class DayResult:
    session: date
    universe_count: int
    candidate_count: int
    signals_fired: int
    entries_accepted: int
    entries_rejected: int
    rejection_reasons: dict[str, int] = field(default_factory=dict)
    positions: list[SimPosition] = field(default_factory=list)
    gross_pnl: Decimal = Decimal("0")
    net_pnl: Decimal = Decimal("0")
    max_concurrent: int = 0
    capital_utilized_pct: Decimal = Decimal("0")
    binding_constraints: dict[str, int] = field(default_factory=dict)
    coverage_note: str = ""


# ── Alpaca REST helpers ───────────────────────────────────────────────────────


def _auth_headers(api_key: str, api_secret: str) -> dict[str, str]:
    return {"APCA-API-KEY-ID": api_key, "APCA-API-SECRET-KEY": api_secret}


async def fetch_minute_bars(
    symbol: str,
    start: datetime,
    end: datetime,
    api_key: str,
    api_secret: str,
    feed: str = "iex",
) -> list[dict]:
    """Fetch 1-minute bars for symbol between start and end (inclusive).

    Returns list of bar dicts with keys: t, o, h, l, c, v.
    Handles pagination and rate-limit 429 (one retry after 1s).
    Returns [] if no data or symbol not found.
    """
    url = f"{_ALPACA_DATA_BASE}/stocks/{symbol}/bars"
    params: dict[str, Any] = {
        "timeframe": "1Min",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "feed": feed,
        "limit": 1000,
    }
    bars: list[dict] = []
    async with httpx.AsyncClient(timeout=30) as client:
        while True:
            resp = await client.get(url, params=params, headers=_auth_headers(api_key, api_secret))
            if resp.status_code == 429:
                await asyncio.sleep(1)
                resp = await client.get(
                    url, params=params, headers=_auth_headers(api_key, api_secret)
                )
            if resp.status_code == 404:
                return []
            resp.raise_for_status()
            data = resp.json()
            bars.extend(data.get("bars") or [])
            token = data.get("next_page_token")
            if not token:
                break
            params["page_token"] = token
    return bars


async def fetch_daily_bars(
    symbol: str,
    start: date,
    end: date,
    api_key: str,
    api_secret: str,
    feed: str = "iex",
) -> list[dict]:
    """Fetch daily bars for ATR and ADV calculation."""
    url = f"{_ALPACA_DATA_BASE}/stocks/{symbol}/bars"
    params: dict[str, Any] = {
        "timeframe": "1Day",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "feed": feed,
        "limit": 1000,
    }
    bars: list[dict] = []
    async with httpx.AsyncClient(timeout=30) as client:
        while True:
            resp = await client.get(url, params=params, headers=_auth_headers(api_key, api_secret))
            if resp.status_code == 429:
                await asyncio.sleep(1)
                resp = await client.get(
                    url, params=params, headers=_auth_headers(api_key, api_secret)
                )
            if resp.status_code == 404:
                return []
            resp.raise_for_status()
            data = resp.json()
            bars.extend(data.get("bars") or [])
            token = data.get("next_page_token")
            if not token:
                break
            params["page_token"] = token
    return bars


# ── Signal helpers ────────────────────────────────────────────────────────────


def _bar_et_time(bar: dict) -> datetime:
    """Parse bar timestamp and return as ET-aware datetime."""
    ts = datetime.fromisoformat(bar["t"].replace("Z", "+00:00"))
    return ts.astimezone(ET)


def simulate_or(intraday_bars: list[dict], atr14_value: Decimal) -> dict | None:
    """Build opening range snapshot from intraday 1-min bars.

    Only includes bars where 09:30:00 <= bar_time < 09:35:00 ET.
    Returns None if no qualifying bars.

    Returned dict: or_open, or_high, or_low, or_close, or_volume (int),
                   is_bullish (bool), atr14 (Decimal).
    """
    qualifying = []
    for bar in intraday_bars:
        t = _bar_et_time(bar).time()
        if alt_orb._OR_START <= t < alt_orb._OR_END:
            qualifying.append(bar)

    if not qualifying:
        return None

    qualifying.sort(key=lambda b: b["t"])

    with localcontext() as ctx:
        ctx.prec = 60
        or_open = Decimal(str(qualifying[0]["o"]))
        or_close = Decimal(str(qualifying[-1]["c"]))
        or_high = max(Decimal(str(b["h"])) for b in qualifying)
        or_low = min(Decimal(str(b["l"])) for b in qualifying)
        or_volume = sum(int(b["v"]) for b in qualifying)

    if or_volume <= 0 or or_open <= 0 or or_high <= 0:
        return None

    return {
        "or_open": or_open,
        "or_high": or_high,
        "or_low": or_low,
        "or_close": or_close,
        "or_volume": or_volume,
        "is_bullish": or_close > or_open,
        "atr14": atr14_value,
    }


def _compute_atr14(daily_bars: list[dict]) -> Decimal | None:
    """Compute Wilder ATR(14) from daily bars. Returns None if insufficient data."""
    if len(daily_bars) < 15:
        return None

    with localcontext() as ctx:
        ctx.prec = 60
        ranges = []
        for a, b in zip(daily_bars, daily_bars[1:], strict=False):  # consecutive pairs
            h = Decimal(str(b["h"]))
            lo = Decimal(str(b["l"]))
            pc = Decimal(str(a["c"]))
            if h < lo or pc <= 0:
                return None
            tr = max(h - lo, abs(h - pc), abs(lo - pc))
            ranges.append(tr)

        if len(ranges) < 14:
            return None

        value = sum(ranges[:14]) / Decimal("14")
        for x in ranges[14:]:
            value = (Decimal("13") * value + x) / Decimal("14")
    return value


# ── Session simulation ────────────────────────────────────────────────────────


def simulate_session_entries(  # noqa: C901 — refactor debt (split this function)
    candidates: list[dict],
    all_bars: dict[str, list[dict]],
    equity: Decimal,
    open_positions: list[SimPosition],
    session_close: datetime,
    capital_ceiling: str = "ACCOUNT_EQUITY",
) -> tuple[list[SimPosition], dict[str, int], dict[str, int]]:
    """Simulate entries for one session across top-20 candidates.

    Processes candidates in RVOL rank order (highest first). Uses shared
    cash state so later candidates see reduced buying power.

    Returns (new_positions, rejection_reasons, binding_constraints).
    """
    entry_cutoff = alt_orb.entry_cutoff_time(session_close)  # RULE_MANIFEST, as live
    finalize_time_et = session_close.replace(hour=9, minute=35, second=30, microsecond=0)

    # Shared state updated as positions are added
    open_risk_usd = sum(p.planned_risk_usd for p in open_positions)
    gross_used_usd = sum(p.entry_price * p.quantity for p in open_positions)
    # cash_free: equity minus gross notional of open positions (conservative)
    cash_free = effective_equity(equity, capital_ceiling) - gross_used_usd
    symbol_used: dict[str, Decimal] = defaultdict(Decimal)
    for p in open_positions:
        symbol_used[p.symbol] += p.entry_price * p.quantity

    new_positions: list[SimPosition] = []
    rejection_reasons: dict[str, int] = defaultdict(int)
    binding_constraints: dict[str, int] = defaultdict(int)
    entered_symbols: set[str] = {p.symbol for p in open_positions}

    for cand in candidates:
        symbol = cand["symbol"]
        or_snap = cand.get("or_snapshot")
        if not or_snap:
            rejection_reasons["NO_OR_DATA"] += 1
            continue
        if not or_snap["is_bullish"]:
            rejection_reasons["BEARISH_DOJI"] += 1
            continue
        if symbol in entered_symbols:
            rejection_reasons["DUPLICATE_SYMBOL"] += 1
            continue

        intraday = all_bars.get(symbol, [])
        atr14_val = or_snap["atr14"]
        or_high = or_snap["or_high"]
        or_volume = or_snap["or_volume"]

        entry_limit = alt_orb.entry_limit_price(or_high, atr14_val)
        if entry_limit is None:
            rejection_reasons["ENTRY_LIMIT_INELIGIBLE"] += 1
            continue

        # Find first bar after finalization where high > OR high (breakout proxy)
        breakout_bar_idx = None
        for i, bar in enumerate(intraday):
            bar_time = _bar_et_time(bar)
            if bar_time <= finalize_time_et:
                continue
            if bar_time >= entry_cutoff:
                break
            if Decimal(str(bar["h"])) > or_high:
                breakout_bar_idx = i
                break

        if breakout_bar_idx is None:
            rejection_reasons["NO_BREAKOUT"] += 1
            continue

        # Fill model: next bar's open vs entry limit.
        # A buy limit at entry_limit is marketable ONLY when ask <= entry_limit.
        # Modelled conservatively via next 1-min bar's open and low.
        next_idx = breakout_bar_idx + 1
        if next_idx >= len(intraday):
            rejection_reasons["NO_NEXT_BAR"] += 1
            continue

        next_bar = intraday[next_idx]
        next_bar_time = _bar_et_time(next_bar)
        if next_bar_time >= entry_cutoff:
            rejection_reasons["ENTRY_WINDOW_EXPIRED"] += 1
            continue

        next_open = Decimal(str(next_bar["o"]))
        next_low = Decimal(str(next_bar["l"]))

        if next_open <= entry_limit:
            # Bar opened at or below limit — immediate fill at open
            fill_price = next_open
        elif next_low <= entry_limit:
            # Bar opened above limit but intrabar low reached it — conservative fill at limit
            # (the order was not immediately marketable but could have filled during the bar)
            fill_price = entry_limit
        else:
            # Bar never touched entry_limit from above — limit order UNFILLED
            rejection_reasons["LIMIT_NEVER_MARKETABLE"] += 1
            continue

        if fill_price <= or_high:
            # fill would be at or below breakout level — invalid
            rejection_reasons["FILL_BELOW_BREAKOUT"] += 1
            continue

        stop_price = alt_orb.stop_reference_price(fill_price, atr14_val)
        if stop_price >= fill_price:
            rejection_reasons["INVALID_STOP"] += 1
            continue

        result: AllocationResult = allocate(
            equity=equity,
            cash_free=cash_free,
            open_risk_usd=open_risk_usd,
            symbol_used_usd=symbol_used[symbol],
            gross_used_usd=gross_used_usd,
            worst_entry_price=fill_price,
            stop_price=stop_price,
            or_volume=or_volume,
            capital_ceiling=capital_ceiling,
        )

        if result.quantity <= 0:
            rejection_reasons[f"ZERO_QTY_{result.binding_constraint}"] += 1
            binding_constraints[result.binding_constraint] += 1
            continue

        qty = result.quantity
        notional = fill_price * qty
        with localcontext() as ctx:
            ctx.prec = 60
            planned_risk = (fill_price - stop_price) * qty + COST_RESERVE_PER_SHARE * qty

        pos = SimPosition(
            symbol=symbol,
            entry_price=fill_price,
            stop_price=stop_price,
            quantity=qty,
            planned_risk_usd=planned_risk,
            entry_time=next_bar_time,
        )
        new_positions.append(pos)
        entered_symbols.add(symbol)

        # Update shared state for subsequent candidates
        open_risk_usd += planned_risk
        gross_used_usd += notional
        cash_free -= notional
        symbol_used[symbol] += notional
        binding_constraints[result.binding_constraint] += 1

    return new_positions, dict(rejection_reasons), dict(binding_constraints)


def simulate_exits(
    positions: list[SimPosition],
    intraday_bars: dict[str, list[dict]],
    session_close: datetime,
) -> list[SimPosition]:
    """Apply stop and EOD exit logic to open positions.

    Stop: if bar.low <= stop_price → exit at stop_price (conservative; no gap modelling).
    EOD: at alt_orb.eod_liquidation_time(session_close) (RULE_MANIFEST
    eod_liquidation_min_before_close, as live) → exit at next bar open (conservative).

    Modifies positions in place and returns them.
    """
    eod_time = alt_orb.eod_liquidation_time(session_close)

    for pos in positions:
        if pos.exit_price is not None:
            continue  # already closed

        bars = intraday_bars.get(pos.symbol, [])
        post_entry = [b for b in bars if _bar_et_time(b) > pos.entry_time]

        exit_price: Decimal | None = None
        exit_time: datetime | None = None
        exit_reason: str | None = None

        for i, bar in enumerate(post_entry):
            bar_time = _bar_et_time(bar)

            # EOD liquidation: sell at next bar's open
            if bar_time >= eod_time:
                if i + 1 < len(post_entry):
                    exit_price = Decimal(str(post_entry[i + 1]["o"]))
                    exit_time = _bar_et_time(post_entry[i + 1])
                    exit_reason = "EOD"
                else:
                    # Use this bar's close — last available
                    exit_price = Decimal(str(bar["c"]))
                    exit_time = bar_time
                    exit_reason = "OPEN_AT_CLOSE"
                break

            # Stop hit: bar low pierced stop price.
            # If bar opened below stop (gap down), fill occurs at bar open (gap slippage).
            # Otherwise fill occurs at stop price (stop-market fill during bar).
            if Decimal(str(bar["l"])) <= pos.stop_price:
                bar_open = Decimal(str(bar["o"]))
                if bar_open < pos.stop_price:
                    # Gap-down: opened below stop — adverse fill at bar open
                    exit_price = bar_open
                else:
                    # Intrabar stop hit — fill at stop price
                    exit_price = pos.stop_price
                exit_time = bar_time
                exit_reason = "STOP"
                break

        if exit_price is None:
            # No bar found after entry — insufficient data
            pos.exit_reason = "INSUFFICIENT_DATA"
            pos.pnl_gross = Decimal("0")
            pos.pnl_net = Decimal("0")
            continue

        pos.exit_price = tick_round_down(exit_price) if exit_reason != "STOP" else exit_price
        pos.exit_time = exit_time
        pos.exit_reason = exit_reason

        with localcontext() as ctx:
            ctx.prec = 60
            gross = (pos.exit_price - pos.entry_price) * pos.quantity
            cost = Decimal("2") * COST_RESERVE_PER_SHARE * pos.quantity
            pos.pnl_gross = gross
            pos.pnl_net = gross - cost

    return positions


# ── Main replay loop ──────────────────────────────────────────────────────────


async def replay_period(  # noqa: C901 — refactor debt (split this function)
    start_date: date,
    end_date: date,
    symbols: list[str],
    equity: Decimal,
    api_key: str,
    api_secret: str,
    feed: str = "iex",
    capital_ceiling: str = "ACCOUNT_EQUITY",
) -> list[DayResult]:
    """Replay ALT-ORB-01 over a date range on the given symbol list.

    - equity rolls forward each session by net P&L.
    - All fills are BAR_MODELED — conservative next-bar-open assumption.
    - Labels INSUFFICIENT_COVERAGE when historical data is missing.
    """
    results: list[DayResult] = []

    # Simple trading day enumeration (Mon–Fri; exchange calendar not enforced here)
    all_dates: list[date] = []
    cur = start_date
    while cur <= end_date:
        if cur.weekday() < 5:  # Mon-Fri only
            all_dates.append(cur)
        cur += timedelta(days=1)

    if not all_dates:
        return results

    # Pre-fetch daily bars for ATR (need 15 days before start)
    daily_lookback_start = start_date - timedelta(days=30)
    logger.info("Fetching daily bars for %d symbols…", len(symbols))
    daily_bars: dict[str, list[dict]] = {}
    for sym in symbols:
        bars = await fetch_daily_bars(
            sym, daily_lookback_start, end_date, api_key, api_secret, feed
        )
        daily_bars[sym] = bars
        await asyncio.sleep(0.05)  # basic rate-limit courtesy

    rolling_equity = effective_equity(equity, capital_ceiling)

    for session_date in all_dates:
        logger.info("Replaying session %s (equity=%.2f)", session_date, rolling_equity)

        # Session open/close in ET
        session_open_et = datetime(
            session_date.year, session_date.month, session_date.day, 9, 30, 0, tzinfo=ET
        )
        session_close_et = datetime(
            session_date.year, session_date.month, session_date.day, 16, 0, 0, tzinfo=ET
        )

        # --- Fetch intraday 1-min bars for this session ---
        intraday_start = session_open_et
        intraday_end = session_close_et
        intraday_bars: dict[str, list[dict]] = {}
        for sym in symbols:
            bars = await fetch_minute_bars(
                sym, intraday_start, intraday_end, api_key, api_secret, feed
            )
            intraday_bars[sym] = bars
            await asyncio.sleep(0.02)

        # --- Build candidates with OR and RVOL ---
        # For each symbol: compute ATR14 from prior 15 daily bars ending day before session
        prior_daily: dict[str, list[dict]] = {}
        or_baselines: dict[str, list[int]] = {}

        for sym in symbols:
            sym_daily = [
                b for b in daily_bars.get(sym, []) if date.fromisoformat(b["t"][:10]) < session_date
            ]
            prior_daily[sym] = sym_daily

            # 14-session OR baseline: opening volume of prior 14 sessions
            or_vols: list[int] = []
            for b in sym_daily[-14:]:
                # We don't have per-session 5-min data for all history here,
                # so approximate with daily volume * typical OR fraction (0.03).
                # Label this approximation clearly.
                or_vols.append(int(int(b["v"]) * 0.03))
            or_baselines[sym] = or_vols

        candidates: list[dict] = []
        universe_count = 0
        for sym in symbols:
            sym_daily = prior_daily.get(sym, [])
            if len(sym_daily) < 15:
                continue
            universe_count += 1

            atr14_val = _compute_atr14(sym_daily[-15:])
            if atr14_val is None or atr14_val < Decimal("0.50"):
                continue

            # Prior close filter: price > $5
            prior_close = Decimal(str(sym_daily[-1]["c"]))
            if prior_close < Decimal("5.00"):
                continue

            # ADV filter (approximate from daily bars)
            adv = sum(
                Decimal(str(b["v"])) * Decimal(str(b["c"])) for b in sym_daily[-20:]
            ) / Decimal("20")
            if adv < Decimal("20000000"):
                continue

            # Build OR for this session
            or_snap = simulate_or(intraday_bars.get(sym, []), atr14_val)
            if or_snap is None:
                continue

            # RVOL
            baseline_vols = or_baselines.get(sym, [])
            rvol_val = alt_orb.rvol(or_snap["or_volume"], baseline_vols)
            if rvol_val is None:
                continue

            candidates.append(
                {
                    "symbol": sym,
                    "asset_id": sym,  # simplified; production uses actual asset ID
                    "rvol": rvol_val,
                    "or_snapshot": or_snap,
                    "atr14": atr14_val,
                    "prior_close": prior_close,
                }
            )

        # Rank by RVOL, take top 20
        ranked = alt_orb.rank_candidates(candidates)
        candidate_count = len(ranked)

        if not ranked:
            results.append(
                DayResult(
                    session=session_date,
                    universe_count=universe_count,
                    candidate_count=0,
                    signals_fired=0,
                    entries_accepted=0,
                    entries_rejected=0,
                    coverage_note="NO_CANDIDATES",
                )
            )
            continue

        # Simulate entries then exits in two passes.
        # LIMITATION (BAR_MODELED): within-session stops do not free capital for
        # later same-session entries. Capital released by an exit during the session
        # is counted starting the NEXT session. A unified chronological event loop
        # would be required for intra-session capital reuse — planned improvement.
        new_positions, rejection_reasons, binding_constraints = simulate_session_entries(
            candidates=ranked,
            all_bars=intraday_bars,
            equity=rolling_equity,
            open_positions=[],
            session_close=session_close_et,
            capital_ceiling=capital_ceiling,
        )

        signals_fired = len(ranked)
        entries_accepted = len(new_positions)
        entries_rejected = signals_fired - entries_accepted

        # Simulate exits
        if new_positions:
            simulate_exits(new_positions, intraday_bars, session_close_et)

        gross_pnl = sum(p.pnl_gross or Decimal("0") for p in new_positions)
        net_pnl = sum(p.pnl_net or Decimal("0") for p in new_positions)
        max_concurrent = entries_accepted
        cap_used_pct = (
            sum(p.entry_price * p.quantity for p in new_positions) / rolling_equity
            if rolling_equity > 0
            else Decimal("0")
        )

        results.append(
            DayResult(
                session=session_date,
                universe_count=universe_count,
                candidate_count=candidate_count,
                signals_fired=signals_fired,
                entries_accepted=entries_accepted,
                entries_rejected=entries_rejected,
                rejection_reasons=rejection_reasons,
                positions=new_positions,
                gross_pnl=gross_pnl,
                net_pnl=net_pnl,
                max_concurrent=max_concurrent,
                capital_utilized_pct=cap_used_pct,
                binding_constraints=binding_constraints,
            )
        )

        # Roll equity forward
        rolling_equity = rolling_equity + net_pnl

    return results


# ── Reporting ─────────────────────────────────────────────────────────────────


def print_summary(results: list[DayResult], initial_equity: Decimal) -> None:
    """Print strategy performance summary. Always prefixed with RESULTS_LABEL."""
    print(f"\nLABEL: {RESULTS_LABEL} — not actual broker fills")
    print("WARNING: Bar-modeled fills use next-bar open as conservative fill proxy.")
    print("         IEX volume baseline is approximated (3% of daily volume).")
    print("         Results CANNOT establish Live qualification.\n")

    all_positions = [p for day in results for p in day.positions if p.pnl_net is not None]
    total_trades = len(all_positions)
    total_days = len(results)

    if total_trades == 0:
        print(f"Sessions: {total_days}  |  Trades: 0  |  INSUFFICIENT_EVIDENCE")
        return

    winners = [p for p in all_positions if (p.pnl_net or Decimal("0")) > 0]
    losers = [p for p in all_positions if (p.pnl_net or Decimal("0")) <= 0]
    win_rate = Decimal(len(winners)) / Decimal(total_trades) * 100
    avg_win = sum(p.pnl_net for p in winners) / len(winners) if winners else Decimal("0")
    avg_loss = sum(p.pnl_net for p in losers) / len(losers) if losers else Decimal("0")

    gross_profit = sum(p.pnl_net for p in winners) if winners else Decimal("0")
    gross_loss = abs(sum(p.pnl_net for p in losers)) if losers else Decimal("0")
    profit_factor = gross_profit / gross_loss if gross_loss > 0 else Decimal("inf")

    # Expectancy in R
    r_values = []
    for p in all_positions:
        planned_risk = p.planned_risk_usd
        if planned_risk > 0:
            r_values.append((p.pnl_net or Decimal("0")) / planned_risk)
    expectancy_r = sum(r_values) / len(r_values) if r_values else Decimal("0")

    # Drawdown
    equity = initial_equity
    peak = equity
    max_dd = Decimal("0")
    for day in results:
        equity += day.net_pnl
        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak if peak > 0 else Decimal("0")
        if dd > max_dd:
            max_dd = dd

    total_net = sum(d.net_pnl for d in results)

    print(f"Sessions traded : {total_days}")
    print(f"Total trades    : {total_trades}")
    print(f"Win rate        : {float(win_rate):.1f}%")
    print(f"Avg win         : ${float(avg_win):,.2f}")
    print(f"Avg loss        : ${float(avg_loss):,.2f}")
    print(f"Profit factor   : {float(profit_factor):.2f}")
    print(f"Expectancy (R)  : {float(expectancy_r):.3f}")
    print(f"Max drawdown    : {float(max_dd * 100):.1f}%")
    print(f"Total net P&L   : ${float(total_net):,.2f}")
    print(f"Initial equity  : ${float(initial_equity):,.2f}")
    print(f"Final equity    : ${float(initial_equity + total_net):,.2f}")

    # Monthly breakdown
    print("\nMonthly P&L:")
    monthly: dict[str, Decimal] = defaultdict(Decimal)
    for day in results:
        key = day.session.strftime("%Y-%m")
        monthly[key] += day.net_pnl
    for month in sorted(monthly):
        print(f"  {month}: ${float(monthly[month]):,.2f}")


# ── CLI entrypoint ────────────────────────────────────────────────────────────


async def main() -> None:
    """CLI entrypoint. Usage:
       python -m app.research.orb_replay START_DATE END_DATE API_KEY API_SECRET [EQUITY] [FEED]
       Dates: YYYY-MM-DD. Equity: float, default 25000. Feed: iex or sip, default iex.

    Example symbols: top US equities by ADV. For a real run, pass a curated list.
    """
    args = sys.argv[1:]
    if len(args) < 4:
        print("Usage: orb_replay START END API_KEY API_SECRET [EQUITY] [FEED]")
        sys.exit(1)

    start_date = date.fromisoformat(args[0])
    end_date = date.fromisoformat(args[1])
    api_key = args[2]
    api_secret = args[3]
    equity = Decimal(args[4]) if len(args) > 4 else Decimal("25000")
    feed = args[5] if len(args) > 5 else "iex"

    # Small default symbol list for demonstration; replace with real universe
    symbols = [
        "AAPL",
        "MSFT",
        "NVDA",
        "TSLA",
        "AMZN",
        "META",
        "GOOGL",
        "AMD",
        "NFLX",
        "ORCL",
        "CRM",
        "SNOW",
        "SHOP",
        "UBER",
        "LYFT",
        "COIN",
        "PLTR",
        "RBLX",
        "U",
        "DDOG",
    ]

    print(f"LABEL: {RESULTS_LABEL}")
    print(f"Running ALT-ORB-01 replay: {start_date} → {end_date}, equity=${equity}, feed={feed}")
    results = await replay_period(start_date, end_date, symbols, equity, api_key, api_secret, feed)
    print_summary(results, equity)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
