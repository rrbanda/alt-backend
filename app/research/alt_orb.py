"""ALT-ORB-01: Opening Range Breakout signal module.

Pure, deterministic, broker-free signal generation.
All price arithmetic uses Decimal; no float allowed in price paths.

Rule provenance labels:
  PUBLISHED_RULE  — confirmed in Zarattini/Barbon/Aziz SFI 24-98 and QuantConnect replication.
  ALT_ADAPTATION  — explicitly selected Altoguarda operational or safety behavior.
  UNVERIFIED      — requires data or broker verification before treating as validated.

Do NOT import broker, DB, HTTP, or I/O modules here.
"""

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_DOWN, Decimal, localcontext
from typing import Any, cast

import pytz

ID = "ALT-ORB-01"
VERSION = "1.0.0"  # immutable; create a successor version for changed signal semantics

FEED_IEX = "iex"
FEED_SIP = "sip"

ET = pytz.timezone("America/New_York")

# Rule manifest labels
PUBLISHED_RULE = "PUBLISHED_RULE"
ALT_ADAPTATION = "ALT_ADAPTATION"
UNVERIFIED = "UNVERIFIED"

RULE_MANIFEST: dict[str, tuple[Any, ...]] = {
    "opening_range_minutes": (5, PUBLISHED_RULE, "09:30-09:35 ET"),
    "rvol_threshold": (
        Decimal("1.0"),
        PUBLISHED_RULE,
        "restored to paper's 1.0 (Zarattini 2024, SSRN 4729284). The strategy uses "
        "rank-based top-20 selection — the threshold is a minimum floor, not a fixed "
        "gate. Candidates are sorted by effective RVOL; the top 20 are frozen. "
        "1.5× on IEX data (~3-5% of consolidated tape) was effectively requiring "
        "30-60× real RVOL on individual stocks, causing zero-candidate days "
        "that have no basis in the research.",
    ),
    "candidate_count": (20, PUBLISHED_RULE),
    "direction": ("long_only", ALT_ADAPTATION, "original paper includes shorts"),
    # NOT the live stop: live stops at the OR low (stop_at_or_low, see "stop_rule" note in
    # exit_rule). Kept only for the backtest's stop_mode="atr_fraction" research variant.
    "stop_atr_multiple": (Decimal("0.10"), ALT_ADAPTATION),
    "entry_chase_d_multiple": (Decimal("0.25"), ALT_ADAPTATION),
    "d_atr_fraction": (Decimal("0.10"), ALT_ADAPTATION),
    "risk_per_trade_pct": (Decimal("0.0025"), ALT_ADAPTATION, "original paper uses 1%"),
    "max_portfolio_risk_pct": (Decimal("0.02"), ALT_ADAPTATION),
    "max_symbol_notional_pct": (
        Decimal("0.10"),
        ALT_ADAPTATION,
        "reduced from 0.20 — intraday concentration limit",
    ),
    "liquidity_cap_pct": (Decimal("0.01"), ALT_ADAPTATION, "1% of OR 5-min volume"),
    "entry_cutoff_min_before_close": (30, ALT_ADAPTATION),
    "eod_liquidation_min_before_close": (15, ALT_ADAPTATION),
    "universe_price_min": (Decimal("5.00"), PUBLISHED_RULE),
    "universe_adv_min_shares": (1_000_000, PUBLISHED_RULE),
    "universe_atr_min": (Decimal("0.50"), PUBLISHED_RULE),
    "rvol_lookback_sessions": (14, PUBLISHED_RULE),
    "atr_lookback_sessions": (14, PUBLISHED_RULE),
    "entry_ttl_seconds": (
        60,
        ALT_ADAPTATION,
        "extended from 10s — allows slower breakouts to fill",
    ),
    "entry_retest_ttl_seconds": (
        600,
        ALT_ADAPTATION,
        "10-minute TTL for retest entries (price already above entry_limit at submission). "
        "When a stock has run above OR_high before the order is placed, the retest to "
        "OR_high level takes minutes, not seconds. 60s TTL was cancelling valid retest "
        "setups too quickly (CBRS Dec 2: ran 10% above OR, limit at OR_high + buffer "
        "cancelled before it could retrace).",
    ),
    "premarket_gap_min_pct": (
        Decimal("0.02"),
        ALT_ADAPTATION,
        "2% gap from prior close → catalyst proxy for universe slot priority",
    ),
    "or_range_min_pct": (
        Decimal("0.001"),
        ALT_ADAPTATION,
        "exclude sub-0.1% OR ranges — spread noise, expressed as fraction of price",
    ),
    "or_range_max_atr_multiple": (
        Decimal("3.0"),
        ALT_ADAPTATION,
        "exclude OR ranges > 3×ATR14 — gap-and-trap filter expressed in ATR units so the "
        "threshold scales correctly with instrument volatility. Research confirms ATR-relative "
        "max is correct; 3×ATR allows FDA approvals and earnings gaps (which have 2-2.5×ATR ORs) "
        "while still excluding extreme gap-and-traps (>3×ATR). Replaces the former 15%-of-price "
        "filter, which was too permissive for large-cap stocks and incorrectly strict for "
        "low-priced high-ATR names.",
    ),
    "spy_sma_period": (
        200,
        ALT_ADAPTATION,
        "SPY below SMA200 is not an entry gate; it feeds the single regime size haircut "
        "= max(0.5, min(SPY<SMA200 0.5, VIX stress 0.5, alt-agi direction, alt-agi tail)) "
        "— correlated regime signals are min'd, never multiplied (orb_entry.compute_entry_size)",
    ),
    "universe_freeze_et": (
        "09:25",
        ALT_ADAPTATION,
        "Build/freeze the stock universe at 09:25 ET from the latest alt-agi premarket scan "
        "(alt-agi re-scans 09:15-09:25 and supersedes its early record). The pre-market "
        "(~08:00) build is kept only as the fallback if the 09:25 rebuild fails or is empty.",
    ),
    "full_universe_rvol_selection": (
        "opt_in",
        PUBLISHED_RULE,
        "Paper-aligned selection (Zarattini, Barbon & Aziz 2024, SSRN 4729284): rank ALL "
        "eligible US stocks (price > $5, 14d avg volume >= 1M, ATR14 > $0.50) by 09:30-09:35 "
        "RVOL vs the 14-session average 09:30-09:35 volume and take the top 20 with RVOL >= 1. "
        "Enabled only by ALTOGUARDA_ORB_FULL_UNIVERSE_RVOL=true (default off). Numerator and "
        "baseline both use the live IEX feed (free plan cannot read same-day SIP bars), so "
        "RVOL is an IEX ratio. The 09:25 premarket universe remains the fallback on any "
        "failure. ETF exclusion is an asset-name heuristic (paper: CRSP share codes 10/11).",
    ),
    "eligibility_hard_exclusions": (
        "HALTED,SPLIT_WITHIN_2_SESSIONS,ILLIQUID",
        ALT_ADAPTATION,
        "At the 09:25 universe freeze and the 09:35 full-universe selection, drop symbols "
        "that alt-agi's deterministic EligibilityAssessment (PUBLIC_OBSERVATION, published "
        "09:15-09:28 ET) marks eligible=false for one of these reason codes; a record that "
        "arrives after the freeze blocks entries in those symbols. Rationale: halted names "
        "cannot be traded; a split within +/-2 sessions corrupts the ATR14 and 14-session RVOL "
        "baselines; illiquid names (< $20M average dollar volume) break the paper's liquidity "
        "assumptions. Exclusions are applied before the stream cap and, on the full-universe "
        "path, before the top-20 RVOL cut, so an excluded name's slot can go to the "
        "next-ranked symbol that passes all normal filters; the 09:25 freeze and 09:30 "
        "re-check themselves only remove. A provably newer record lifts a HALTED exclusion "
        "when the symbol is eligible or resumed (entry gate only: a name already removed "
        "from the universe is not re-added; after the candidate freeze only candidates); "
        "SPLIT_WITHIN_2_SESSIONS and ILLIQUID are sticky for the session. Coverage: alt-agi "
        "assesses only its premarket-scan symbols; ADV-fallback and full-universe names "
        "absent from the scan are unassessed and never excluded (fail open). A missing, stale, "
        "malformed or non-deterministic record means no exclusions (fail open). Toggle: "
        "ALTOGUARDA_ORB_ELIGIBILITY_EXCLUSIONS; codes: ALTOGUARDA_ORB_ELIGIBILITY_HARD_REASONS. "
        "Recording (app/orb_event_risk_log.py, observe-only): each ineligible symbol is logged "
        "INFO 'eligibility excluded (enforced)' when one of these codes applies and the toggle "
        "is on, else WARNING 'would-block (log-only)'; event-calendar flags are log-only.",
    ),
    "max_names_per_sector": (
        6,
        ALT_ADAPTATION,
        "At most 6 scan-universe stock slots per TradingView sector (concentration cap). "
        "Rows without a sector are uncapped. ETF floor slots are exempt.",
    ),
    "candle_confirm_seconds": (
        60,
        ALT_ADAPTATION,
        "require price above OR high for 60s before submitting entry",
    ),
    # profit_target_r (2R limit sell) REMOVED — superseded by exit_rule below.
    "exit_rule": (
        "stop_or_eod",
        PUBLISHED_RULE,
        "No profit target. Exit only via the protective stop or the EOD flatten "
        "(eod_liquidation_min_before_close). Zarattini, Barbon & Aziz (2024, SSRN 4729284) "
        "hold ORB trades to the close: the strategy has a low win rate and its edge comes "
        "from a small number of large winners, which a fixed 2R target truncates. The stop "
        "is attached to the entry as an Alpaca OTO (one-triggers-other) stop_loss leg; no "
        "take-profit leg is ever submitted.",
    ),
    "no_leverage": (True, ALT_ADAPTATION),
    "no_shorts": (True, ALT_ADAPTATION),
    # vwap_filter removed: entry_limit = OR_high + 0.025*ATR always exceeds OR VWAP proxy for
    # bullish ORs — the check was mathematically always False (dead code). The 60s confirmation
    # already ensures price remains above OR_high (above VWAP) at entry.
    # No 10:00-10:30 entry dead zone: removed from live on 2026-12-01 (20f0ada) — no
    # supporting evidence; Zarattini et al. (2024) find none in the 09:35-15:30 window.
    # Entries run from OR finalization to entry_cutoff_min_before_close.
    "breakeven_at_r": (
        None,
        ALT_ADAPTATION,
        "Move the stop to entry once profit reaches this many R; None = disabled. Disabled "
        "to match the validated backtest (production preset breakeven_at_r=None). Enable "
        "only on backtest evidence (experiment runner); the original OR-low stop bounds "
        "the loss either way.",
    ),
    # Regime playbooks (ALT_ADAPTATION): {condition: {rule: value}}. At session start the
    # worker applies the FIRST condition in PLAYBOOK_CONDITIONS order that holds (its own
    # pre-session SPY/VIX regime check) to entry_cutoff_min_before_close /
    # eod_liquidation_min_before_close / breakeven_at_r for that session only. Empty = no
    # playbook (every session uses the values above). Written only by a merged,
    # backtest-validated experiment promotion (backtest/experiment_promoter); keep this
    # entry on ONE line — the promotion edits it textually. breakeven_at_r values are
    # strings ("1.0") or None.
    "regime_playbooks": ({}, ALT_ADAPTATION),  # noqa: E501 — one line: promotion edits it
    # ── Sector rotation filter (ALT_ADAPTATION) ──────────────────────────────
    # Block individual stock entries when their sector ETF is below its 5-day SMA.
    # Rationale: ORB breakouts in stocks within weak sectors have significantly lower
    # win rates (sector headwind overwhelms stock-specific catalyst). SPY/QQQ ETF floor
    # entries are exempt — they represent the market itself, not a sector bet.
    # Sources: Relative strength studies in Kirkpatrick & Dahlquist (2010), Ch. 18;
    # sector breadth as ORB filter confirmed by TradingView community back-tests.
    "sector_rotation_filter_enabled": (
        False,
        ALT_ADAPTATION,
        "Block stock entries when sector ETF < 20-day SMA. ETF floor (SPY/QQQ) exempt."
        " OFF until backtested: through 2026-12-19 candidates carried no sector, so the gate"
        " never blocked anything and every live/backtest result so far is without it."
        " Enable only via a validated experiment.",
    ),
    "sector_sma_period_days": (
        20,
        ALT_ADAPTATION,
        "20-day SMA period for sector ETF rotation filter — 1 month of sessions, the standard"
        " short-term trend reference used by day and swing traders (stock above/below 20MA)."
        " Blocks entries only when a sector is in a sustained downtrend, not on routine 2-3 day"
        " pullbacks. 5-day was flipping entire sector blocks off on single weak sessions.",
    ),
}

# Opening range window: [OR_START, OR_END)
_OR_START = time(9, 30, 0)
_OR_END = time(9, 35, 0)
_ENTRY_CUTOFF_DELTA = timedelta(minutes=int(RULE_MANIFEST["entry_cutoff_min_before_close"][0]))
EOD_LIQUIDATION_DELTA = timedelta(
    minutes=int(RULE_MANIFEST["eod_liquidation_min_before_close"][0])
)
_BASE_ENTRY_CUTOFF_DELTA = _ENTRY_CUTOFF_DELTA
_BASE_EOD_LIQUIDATION_DELTA = EOD_LIQUIDATION_DELTA


@dataclass(frozen=True)
class SessionRules:
    """The timing / breakeven rules in force for one session: RULE_MANIFEST, or a regime
    playbook. Held on ORBSessionState.rules (never module state), so one session's
    playbook cannot leak into another or into a concurrent test."""

    entry_cutoff: timedelta
    eod_liquidation: timedelta
    breakeven_at_r: Decimal | None


BASE_RULES = SessionRules(
    entry_cutoff=_BASE_ENTRY_CUTOFF_DELTA,
    eod_liquidation=_BASE_EOD_LIQUIDATION_DELTA,
    breakeven_at_r=RULE_MANIFEST["breakeven_at_r"][0],
)


def config() -> dict[str, Any]:
    """Return the immutable strategy configuration dict with a canonical sha256 digest.

    The digest covers all strategy parameters so it can be persisted alongside every
    signal, candidate and trade for auditability. Never mutate a registered config;
    create a successor VERSION instead.
    """
    cfg: dict[str, Any] = {
        "id": ID,
        "version": VERSION,
        "rules": {
            k: {"value": str(v[0]), "provenance": v[1], "note": v[2] if len(v) > 2 else ""}
            for k, v in RULE_MANIFEST.items()
        },
    }
    # Digest covers only stable content (exclude the digest itself)
    serialized = json.dumps(cfg, sort_keys=True, default=str, ensure_ascii=True)
    digest = hashlib.sha256(serialized.encode()).hexdigest()
    cfg["digest"] = digest
    return cfg


def tick_round_down(price: Decimal) -> Decimal:
    """Round price down to the valid broker tick.

    Tick size: $0.01 for price >= $1.00, $0.0001 for price < $1.00
    (per Alpaca documentation for US equities).

    Raises ValueError for non-positive prices.
    """
    if not isinstance(price, Decimal):
        raise TypeError(f"price must be Decimal, got {type(price)}")
    if price <= 0:
        raise ValueError(f"price must be positive, got {price}")
    tick = Decimal("0.01") if price >= Decimal("1.00") else Decimal("0.0001")
    return price.quantize(tick, rounding=ROUND_DOWN)


def atr14(bars: Sequence[Any]) -> Decimal:
    """Wilder ATR(14) using true-range formula.

    TR = max(high - low, |high - prev_close|, |low - prev_close|)
    ATR initialised as simple mean of first 14 TRs, then Wilder-smoothed.

    Requires at least 15 bars (to produce 14 TR values).
    Bars must have .high, .low, .close attributes as Decimal.

    Raises ValueError for insufficient data or invalid OHLC values.
    """
    if len(bars) < 15:
        raise ValueError(f"atr14 requires >= 15 bars, got {len(bars)}")

    with localcontext() as ctx:
        ctx.prec = 60
        ranges = []
        for a, b in zip(bars, bars[1:], strict=False):  # consecutive pairs
            h, lo, pc = Decimal(str(b.high)), Decimal(str(b.low)), Decimal(str(a.close))
            if h < lo:
                raise ValueError(f"bar high {h} < low {lo}")
            if pc <= 0:
                raise ValueError(f"prior close {pc} must be positive")
            tr = max(h - lo, abs(h - pc), abs(lo - pc))
            ranges.append(tr)

        if len(ranges) < 14:
            raise ValueError(f"Need >= 14 TR values, got {len(ranges)}")

        value = sum(ranges[:14]) / Decimal("14")
        for x in ranges[14:]:
            value = (Decimal("13") * value + x) / Decimal("14")

    return value


def opening_range(observations: Sequence[Any]) -> dict[str, Any] | None:
    """Aggregate opening-range observations into an OR snapshot.

    Accepts either:
    - Bar objects with .open, .high, .low, .close, .volume, .timestamp attributes
    - Trade objects with .price, .size, .timestamp attributes

    Only includes observations where 09:30:00 <= timestamp.time() < 09:35:00 ET.
    Returns None if no qualifying observations.

    Returned dict keys: or_open, or_high, or_low, or_close, or_volume, is_bullish
    All prices are Decimal.
    """
    if not observations:
        return None

    bars = []
    trades = []
    for obs in observations:
        if hasattr(obs, "open"):
            bars.append(obs)
        elif hasattr(obs, "price"):
            trades.append(obs)
        else:
            raise ValueError(f"Unknown observation type: {type(obs)}")

    def _in_window(ts: datetime) -> bool:
        et = ts.astimezone(ET)
        t = et.time()
        return _OR_START <= t < _OR_END

    if bars:
        qualifying = [b for b in bars if _in_window(b.timestamp)]
        if not qualifying:
            return None
        qualifying.sort(key=lambda b: b.timestamp)
        with localcontext() as ctx:
            ctx.prec = 60
            or_open = Decimal(str(qualifying[0].open))
            or_close = Decimal(str(qualifying[-1].close))
            or_high = max(Decimal(str(b.high)) for b in qualifying)
            or_low = min(Decimal(str(b.low)) for b in qualifying)
            or_volume = sum(int(b.volume) for b in qualifying)
    else:
        qualifying = [t for t in trades if _in_window(t.timestamp)]
        if not qualifying:
            return None
        qualifying.sort(key=lambda t: t.timestamp)
        with localcontext() as ctx:
            ctx.prec = 60
            or_open = Decimal(str(qualifying[0].price))
            or_close = Decimal(str(qualifying[-1].price))
            or_high = max(Decimal(str(t.price)) for t in qualifying)
            or_low = min(Decimal(str(t.price)) for t in qualifying)
            or_volume = sum(int(t.size) for t in qualifying)

    if or_volume <= 0:
        return None

    return {
        "or_open": or_open,
        "or_high": or_high,
        "or_low": or_low,
        "or_close": or_close,
        "or_volume": or_volume,
        "is_bullish": or_close > or_open,
    }


def rvol(current_vol: int, baseline_vols: Sequence[int | None]) -> Decimal | None:
    """Calculate Relative Volume: current_OR_vol / mean(prior_14_session_OR_vols).

    Returns None if:
    - Fewer than 14 baseline observations
    - Any baseline value is None (missing/unavailable — do not substitute)
    - Denominator (mean) is zero

    Uses the last 14 entries of baseline_vols.
    Both numerator and denominator must be from the same feed (IEX or SIP).
    """
    if len(baseline_vols) < 14:
        return None
    last14 = list(baseline_vols[-14:])
    if any(v is None for v in last14):
        return None
    if any(v < 0 for v in last14):  # type: ignore[operator]
        raise ValueError("baseline volumes must be non-negative")

    with localcontext() as ctx:
        ctx.prec = 60
        mean_vol = sum(Decimal(str(v)) for v in last14) / Decimal("14")
        if mean_vol == 0:
            return None
        return Decimal(str(current_vol)) / mean_vol


def rank_candidates(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Filter and rank candidates by RVOL.

    Input: list of dicts with keys 'symbol' (str), 'asset_id' (str), 'rvol' (Decimal | None).
    Output: top 20 with rvol >= 1.0, sorted by rvol descending then asset_id ascending,
            each dict extended with 'rvol_rank' (1-indexed).

    Symbols with rvol=None are excluded.
    """
    threshold = RULE_MANIFEST["rvol_threshold"][0]  # Decimal("1.0")
    eligible = [c for c in candidates if c.get("rvol") is not None and c["rvol"] >= threshold]
    # Stable sort: primary descending RVOL, secondary ascending asset_id for deterministic tie-break
    eligible.sort(key=lambda c: (-c["rvol"], c["asset_id"]))
    top20 = eligible[:20]
    for i, c in enumerate(top20, start=1):
        c = dict(c)
        c["rvol_rank"] = i
        top20[i - 1] = c
    return top20


def entry_limit_price(or_high: Decimal, atr: Decimal) -> Decimal | None:
    """Calculate the bounded marketable buy limit price.

    D = 0.10 * ATR14  (stop distance unit)
    MaxEntryPrice = OR_high + 0.25 * D, rounded DOWN to valid tick.

    Returns None if:
    - Rounded price <= or_high (no tradable price above breakout — ineligible per §11).
    - atr is zero or negative.

    Raises ValueError for invalid inputs.
    """
    if atr <= 0:
        raise ValueError(f"atr must be positive, got {atr}")
    if or_high <= 0:
        raise ValueError(f"or_high must be positive, got {or_high}")

    with localcontext() as ctx:
        ctx.prec = 60
        d = Decimal("0.10") * atr
        raw = or_high + Decimal("0.25") * d
        rounded = tick_round_down(raw)

    if rounded <= or_high:
        return None
    return rounded


def stop_reference_price(worst_entry: Decimal, atr: Decimal) -> Decimal:
    """Calculate the initial static protective stop price.

    StopPrice = worst_entry - 0.10 * ATR14, rounded DOWN to valid tick.

    The stop reference is calculated from the WORST PERMITTED entry price (not the
    actual fill, which is unknown pre-entry). After fill, recalculate from actual
    weighted average fill price per §13.

    Raises ValueError for invalid inputs or if stop would be <= 0.
    """
    if atr <= 0:
        raise ValueError(f"atr must be positive, got {atr}")
    if worst_entry <= 0:
        raise ValueError(f"worst_entry must be positive, got {worst_entry}")

    with localcontext() as ctx:
        ctx.prec = 60
        raw = worst_entry - Decimal("0.10") * atr
        if raw <= 0:
            raise ValueError(f"stop price {raw} <= 0 — invalid stop placement")
        rounded = tick_round_down(raw)

    if rounded <= 0:
        raise ValueError(f"stop price {rounded} after rounding <= 0")
    return rounded


def is_entry_eligible(
    or_snapshot: dict[str, Any],
    now: datetime,
    session_close: datetime,
    finalized_at: datetime,
    rules: SessionRules = BASE_RULES,
) -> tuple[bool, str]:
    """Check whether a symbol is currently eligible for a new entry.

    Rules:
    1. Opening range must be bullish (OR close > OR open).
    2. now must be strictly after finalized_at (opening range finalized).
    3. now must be strictly before the entry cutoff (session_close minus
       RULE_MANIFEST["entry_cutoff_min_before_close"]).

    Returns (True, "ELIGIBLE") or (False, rejection_code).
    """
    if not or_snapshot.get("is_bullish"):
        return False, "BEARISH_OR_DOJI"

    if now <= finalized_at:
        return False, "BEFORE_FINALIZATION"

    if now >= entry_cutoff_time(session_close, rules):
        return False, "ENTRY_WINDOW_CLOSED"

    return True, "ELIGIBLE"


def is_breakout(
    last_price: Decimal,
    or_high: Decimal,
    prev_price: Decimal | None,
) -> bool:
    """Detect a fresh breakout crossing from at-or-below to above the OR high.

    A breakout is detected when:
    - last_price > or_high, AND
    - prev_price is None (first observation, treated as fresh) OR prev_price <= or_high.

    This prevents re-entering on a price that is already above the level
    without a fresh crossing. The caller must re-arm crossing state after
    any observation at or below or_high to allow a new breakout.

    Does NOT fire if last_price <= or_high.
    """
    if last_price <= or_high:
        return False
    if prev_price is None:
        return True  # first observation above level after finalization is a valid crossing
    return prev_price <= or_high


def signal_id(
    session: date,
    symbol: str,
    trigger_time: datetime,
    or_high: Decimal,
    feed: str,
) -> str:
    """Generate a deterministic sha256 signal identifier.

    Encodes: strategy ID, version, session date, symbol, trigger timestamp (ISO),
    or_high (string), feed. Same inputs always produce the same ID.
    """
    payload = json.dumps(
        {
            "strategy": ID,
            "version": VERSION,
            "session": session.isoformat(),
            "symbol": symbol,
            "trigger_time": trigger_time.isoformat(),
            "or_high": str(or_high),
            "feed": feed,
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode()).hexdigest()


# ── Regime playbooks ──────────────────────────────────────────────────────────
PLAYBOOK_CONDITIONS: tuple[str, ...] = ("spy_below_sma200", "vix_stress")
PLAYBOOK_RULES: tuple[str, ...] = (
    "entry_cutoff_min_before_close", "eod_liquidation_min_before_close", "breakeven_at_r",
)
# Same bounds as the experiment catalog (backtest/experiment_catalog.py PARAM_SPECS): the
# EOD start must stay ahead of the final flat check (orb_eod EOD_FINAL_MARGIN, 2 min).
# (keyed via PLAYBOOK_RULES, not literals: the promoter edits RULE_MANIFEST textually and a
# second '"<rule>": (' occurrence would make its pattern ambiguous)
PLAYBOOK_MINUTE_BOUNDS: dict[str, tuple[int, int]] = dict(
    zip(PLAYBOOK_RULES[:2], ((30, 180), (5, 30)), strict=True))
def active_playbook(
    spy_below_sma200: bool, vix_stress: bool,
    playbooks: dict[str, dict[str, Any]] | None = None,
) -> tuple[str | None, dict[str, Any]]:
    """(condition, rule values) of the playbook that applies to a session, or (None, {}).

    The first condition in PLAYBOOK_CONDITIONS order that holds AND has a non-empty
    playbook wins (one playbook per session; no stacking)."""
    books = RULE_MANIFEST["regime_playbooks"][0] if playbooks is None else playbooks
    flags = {"spy_below_sma200": bool(spy_below_sma200), "vix_stress": bool(vix_stress)}
    for cond in PLAYBOOK_CONDITIONS:
        book = books.get(cond) if isinstance(books, dict) else None
        if flags[cond] and isinstance(book, dict) and book:
            return cond, dict(book)
    return None, {}


def validate_playbook_values(values: dict[str, Any]) -> list[str]:
    """Problems with one playbook's rule values ([] = valid)."""
    errors: list[str] = []
    for k, v in values.items():
        if k not in PLAYBOOK_RULES:
            errors.append(f"{k}: not a playbook rule {PLAYBOOK_RULES}")
        elif k == "breakeven_at_r":
            if v is not None:
                try:
                    if not Decimal(str(v)) > 0:
                        errors.append("breakeven_at_r must be > 0 or None")
                except Exception:  # noqa: BLE001
                    errors.append("breakeven_at_r must be a decimal string or None")
        elif isinstance(v, bool) or not isinstance(v, int) or v <= 0:
            errors.append(f"{k} must be a positive integer (minutes)")
        elif not PLAYBOOK_MINUTE_BOUNDS[k][0] <= v <= PLAYBOOK_MINUTE_BOUNDS[k][1]:
            lo, hi = PLAYBOOK_MINUTE_BOUNDS[k]
            errors.append(f"{k} must be within [{lo}, {hi}] minutes")
    cut = values.get("entry_cutoff_min_before_close",
                     int(_BASE_ENTRY_CUTOFF_DELTA.total_seconds() // 60))
    eod = values.get("eod_liquidation_min_before_close",
                     int(_BASE_EOD_LIQUIDATION_DELTA.total_seconds() // 60))
    if not errors and cut < eod:
        errors.append("entry cutoff must not be later than the EOD liquidation start")
    return errors


def session_rules(values: dict[str, Any] | None) -> tuple[SessionRules, dict[str, Any]]:
    """(rules, values applied) for a session given a playbook's values
    (``active_playbook``). Starts from BASE_RULES; invalid values are refused (the base
    rules stay in force, applied = {}). Pure."""
    values = dict(values or {})
    if not values or validate_playbook_values(values):
        return BASE_RULES, {}
    rules = BASE_RULES
    if "entry_cutoff_min_before_close" in values:
        rules = replace(rules, entry_cutoff=timedelta(
            minutes=int(values["entry_cutoff_min_before_close"])))
    if "eod_liquidation_min_before_close" in values:
        rules = replace(rules, eod_liquidation=timedelta(
            minutes=int(values["eod_liquidation_min_before_close"])))
    if "breakeven_at_r" in values:
        v = values["breakeven_at_r"]
        rules = replace(rules, breakeven_at_r=None if v is None else Decimal(str(v)))
    return rules, values


def eod_liquidation_time(session_close: datetime, rules: SessionRules = BASE_RULES) -> datetime:
    """Return the time to begin EOD liquidation (the session rules' EOD lead, by default
    RULE_MANIFEST["eod_liquidation_min_before_close"], before the scheduled close)."""
    return session_close - rules.eod_liquidation


def entry_cutoff_time(session_close: datetime, rules: SessionRules = BASE_RULES) -> datetime:
    """Return the last time a new entry may be submitted (the session rules' cutoff, by
    default RULE_MANIFEST["entry_cutoff_min_before_close"], before the scheduled close)."""
    return session_close - rules.entry_cutoff


def stop_at_or_low(or_low: Decimal) -> Decimal:
    """Stop at the opening range low — natural ORB invalidation level.

    If price returns below the OR low, the breakout has structurally failed.
    Wider than 0.10×ATR but prevents noise-triggered stop-outs.
    """
    if not isinstance(or_low, Decimal):
        raise TypeError(f"or_low must be Decimal, got {type(or_low)}")
    if or_low <= 0:
        raise ValueError(f"or_low must be positive, got {or_low}")
    return tick_round_down(or_low)


def is_range_valid(
    or_high: Decimal,
    or_low: Decimal,
    atr: Decimal | None = None,
) -> tuple[bool, str]:
    """Check whether the OR range width is in the tradeable zone.

    Excludes:
    - Sub-0.1% range (of price): spread noise dominates — instrument-agnostic floor.
    - Over 3×ATR14: gap-and-trap risk, scaled to instrument volatility.
      A $50 biotech with $2 ATR can have a 10% OR on FDA day (= 2.5×ATR — valid).
      A $500 large-cap with $5 ATR rarely has a >3% OR without a trap.
      ATR scaling is research-confirmed superior to a flat price-% ceiling.

    Returns (True, "VALID") or (False, rejection_reason).
    """
    if or_low <= 0 or or_high <= or_low:
        return False, "INVALID_OR_BOUNDARIES"
    with localcontext() as ctx:
        ctx.prec = 60
        or_range = or_high - or_low
        range_pct = or_range / or_low
        min_pct = RULE_MANIFEST["or_range_min_pct"][0]
        if range_pct < min_pct:
            return False, "RANGE_TOO_NARROW"
        if atr is not None and atr > 0:
            max_multiple = RULE_MANIFEST["or_range_max_atr_multiple"][0]
            if or_range > max_multiple * atr:
                return False, "RANGE_TOO_WIDE"
    return True, "VALID"


def compute_vwap_or(or_high: Decimal, or_low: Decimal, or_close: Decimal) -> Decimal:
    """Opening range VWAP proxy using the typical-price formula.

    VWAP = (high + low + close) / 3 — standard OHLC typical price.
    Accurate for a single-bar OR period where per-tick volume isn't tracked.
    Stored in the candidate dict for analytics and logging. No entry gate uses it
    (entry_limit = OR_high + 0.025*ATR always exceeds this value for any valid OR).

    Raises ValueError for non-positive inputs.
    """
    for name, val in (("or_high", or_high), ("or_low", or_low), ("or_close", or_close)):
        if not isinstance(val, Decimal):
            raise TypeError(f"{name} must be Decimal")
        if val <= 0:
            raise ValueError(f"{name} must be positive, got {val}")
    if or_high < or_low:
        raise ValueError(f"or_high ({or_high}) must be >= or_low ({or_low})")
    with localcontext() as ctx:
        ctx.prec = 60
        return (or_high + or_low + or_close) / Decimal("3")


if __name__ == "__main__":
    from types import SimpleNamespace

    UTC = UTC
    failures: list[str] = []

    def check(label: str, expr: bool) -> None:
        if not expr:
            failures.append(label)
            print(f"  FAIL: {label}")
        else:
            print(f"  ok:   {label}")

    print("=== config() ===")
    cfg = config()
    check("has digest", "digest" in cfg and len(cfg["digest"]) == 64)
    check("digest stable", config()["digest"] == cfg["digest"])
    check("version 1.0.0", cfg["version"] == VERSION)

    print("=== tick_round_down() ===")
    check("100.123 -> 100.12", tick_round_down(Decimal("100.123")) == Decimal("100.12"))
    check("0.9999 -> 0.9999 (< $1)", tick_round_down(Decimal("0.9999")) == Decimal("0.9999"))
    check("0.56789 -> 0.5678", tick_round_down(Decimal("0.56789")) == Decimal("0.5678"))
    try:
        tick_round_down(Decimal("-1"))
        check("negative price raises", False)
    except ValueError:
        check("negative price raises", True)

    print("=== atr14() ===")
    # 15 bars: flat prices → TR = 0 each time
    flat = [SimpleNamespace(high=Decimal("10"), low=Decimal("10"), close=Decimal("10"))] * 15
    flat_atr = atr14(flat)
    check("flat bars ATR == 0", flat_atr == 0)
    # 15 bars: each with TR = 1 → ATR = 1
    unit = [SimpleNamespace(high=Decimal("11"), low=Decimal("10"), close=Decimal("10"))] * 15
    check("unit TR bars ATR == 1", atr14(unit) == Decimal("1"))
    try:
        atr14(flat[:14])
        check("< 15 bars raises", False)
    except ValueError:
        check("< 15 bars raises", True)

    print("=== opening_range() ===")
    # Bar input
    b1 = SimpleNamespace(
        open=Decimal("10"),
        high=Decimal("11"),
        low=Decimal("9"),
        close=Decimal("10.5"),
        volume=1000,
        timestamp=datetime(2024, 1, 2, 14, 30, 0, tzinfo=UTC),
    )  # 09:30 ET
    b2 = SimpleNamespace(
        open=Decimal("10.5"),
        high=Decimal("12"),
        low=Decimal("10"),
        close=Decimal("11"),
        volume=2000,
        timestamp=datetime(2024, 1, 2, 14, 31, 0, tzinfo=UTC),
    )  # 09:31 ET
    or_snap = cast(dict[str, Any], opening_range([b1, b2]))
    check("or_open from first bar", or_snap["or_open"] == Decimal("10"))
    check("or_close from last bar", or_snap["or_close"] == Decimal("11"))
    check("or_high max", or_snap["or_high"] == Decimal("12"))
    check("or_volume sum", or_snap["or_volume"] == 3000)
    check("is_bullish True", or_snap["is_bullish"])
    # Bar outside window (09:35 ET = 14:35 UTC)
    b_late = SimpleNamespace(
        open=Decimal("15"),
        high=Decimal("16"),
        low=Decimal("14"),
        close=Decimal("15"),
        volume=500,
        timestamp=datetime(2024, 1, 2, 14, 35, 0, tzinfo=UTC),
    )
    check("bar outside window excluded", opening_range([b_late]) is None)

    print("=== rvol() ===")
    baseline = [1000] * 14
    check("rvol 1.5x", rvol(1500, baseline) == Decimal("1.5"))
    check("rvol exactly 1.0", rvol(1000, baseline) == Decimal("1"))
    check("< 14 baseline returns None", rvol(1000, [1000] * 13) is None)
    check("None in baseline returns None", rvol(1000, [None] + [1000] * 13) is None)
    check("zero mean returns None", rvol(1000, [0] * 14) is None)

    print("=== rank_candidates() ===")
    cands = [
        {"symbol": "AAPL", "asset_id": "a1", "rvol": Decimal("3.0")},
        {"symbol": "TSLA", "asset_id": "a2", "rvol": Decimal("5.0")},
        {"symbol": "NVDA", "asset_id": "a3", "rvol": Decimal("0.5")},  # below threshold
        {"symbol": "MSFT", "asset_id": "a4", "rvol": Decimal("5.0")},  # tie with TSLA
    ]
    ranked = rank_candidates(cands)
    check("excludes below threshold", len(ranked) == 3)
    check("rank 1 by rvol then asset_id", ranked[0]["symbol"] == "TSLA")  # a2 < a4 alphabetically
    check("rank 2 MSFT", ranked[1]["symbol"] == "MSFT")
    check("rank 3 AAPL", ranked[2]["symbol"] == "AAPL")
    check("rvol_rank field set", ranked[0]["rvol_rank"] == 1)

    print("=== entry_limit_price() ===")
    # or_high=100, atr=10 → D=1.0 → limit = 100 + 0.25 = 100.25
    lp = entry_limit_price(Decimal("100"), Decimal("10"))
    check("entry limit 100.25", lp == Decimal("100.25"))
    # Very small ATR → 0.25*D rounds to same as or_high → None
    tiny = entry_limit_price(Decimal("100.00"), Decimal("0.001"))
    check("tiny ATR returns None (ineligible)", tiny is None)

    print("=== stop_reference_price() ===")
    # entry=100, atr=10 → stop = 100 - 1.00 = 99.00
    sp = stop_reference_price(Decimal("100"), Decimal("10"))
    check("stop 99.00", sp == Decimal("99.00"))
    # entry=5.05, atr=0.50 → stop = 5.05 - 0.05 = 5.00
    sp2 = stop_reference_price(Decimal("5.05"), Decimal("0.50"))
    check("stop 5.00", sp2 == Decimal("5.00"))

    print("=== is_entry_eligible() ===")
    close = datetime(2024, 1, 2, 21, 0, 0, tzinfo=UTC)  # 16:00 ET
    fin = datetime(2024, 1, 2, 14, 35, 30, tzinfo=UTC)  # 09:35:30 ET
    now_ok = datetime(2024, 1, 2, 18, 0, 0, tzinfo=UTC)  # 13:00 ET — in window
    or_bull = {"is_bullish": True}
    or_bear = {"is_bullish": False}
    check(
        "bullish in window eligible",
        is_entry_eligible(or_bull, now_ok, close, fin) == (True, "ELIGIBLE"),
    )
    check(
        "bearish rejected", is_entry_eligible(or_bear, now_ok, close, fin)[1] == "BEARISH_OR_DOJI"
    )
    # 15:35 ET = 20:35 UTC → cutoff is 15:30 ET → rejected
    now_late = datetime(2024, 1, 2, 20, 35, 0, tzinfo=UTC)
    check(
        "past cutoff rejected",
        is_entry_eligible(or_bull, now_late, close, fin)[1] == "ENTRY_WINDOW_CLOSED",
    )

    print("=== is_breakout() ===")
    check("crosses above", is_breakout(Decimal("10.01"), Decimal("10.00"), Decimal("9.99")))
    check(
        "already above no cross",
        not is_breakout(Decimal("10.05"), Decimal("10.00"), Decimal("10.01")),
    )
    check(
        "at or_high not breakout",
        not is_breakout(Decimal("10.00"), Decimal("10.00"), Decimal("9.90")),
    )
    check(
        "first observation above is breakout", is_breakout(Decimal("10.01"), Decimal("10.00"), None)
    )

    print("=== signal_id() ===")
    sid1 = signal_id(
        date(2024, 1, 2),
        "AAPL",
        datetime(2024, 1, 2, 14, 36, 0, tzinfo=UTC),
        Decimal("150.25"),
        FEED_IEX,
    )
    sid2 = signal_id(
        date(2024, 1, 2),
        "AAPL",
        datetime(2024, 1, 2, 14, 36, 0, tzinfo=UTC),
        Decimal("150.25"),
        FEED_IEX,
    )
    check("signal_id deterministic", sid1 == sid2)
    sid3 = signal_id(
        date(2024, 1, 2),
        "TSLA",
        datetime(2024, 1, 2, 14, 36, 0, tzinfo=UTC),
        Decimal("150.25"),
        FEED_IEX,
    )
    check("different symbol different id", sid1 != sid3)

    if failures:
        print(f"\n{len(failures)} test(s) FAILED: {failures}")
        raise SystemExit(1)
    else:
        print("\nAll tests passed.")
