"""What may not be tuned (not_backtestable) and engine-vs-live fidelity gaps."""

from __future__ import annotations

from typing import Any

# Patchable names (engine_features, fidelity_gaps, current_values) are looked up on the
# package at call time, so monkeypatching backtest.experiment_catalog.<name> still
# reaches every caller (as it did when the catalog was a single module).
from backtest import experiment_catalog as _pkg
from backtest.experiment_catalog.features import EngineFeatures, active_specs
from backtest.experiment_catalog.promotion import PROMOTION_MAP
from backtest.experiment_catalog.specs import PARAM_SPECS

# ---------------------------------------------------------------------------
# What may not be tuned, and why (verified against the code on origin/main)
# ---------------------------------------------------------------------------

_NB_COMMON: tuple[str, ...] = (
    "max_names_per_sector: live sector cap (RULE_MANIFEST max_names_per_sector, orb_scan / "
    "orb_full_universe); no sector reference in the backtest",
    "doubtful-tier size cut (alt-agi CandidateRanking tier; config flag)",
    "eligibility exclusions (HALTED / SPLIT_WITHIN_2_SESSIONS / ILLIQUID from alt-agi)",
    "event-calendar rules (alt-agi EventCalendar; log-only live)",
    "sector rotation filter (orb_universe, sector ETF vs 5-day SMA)",
    "opening_range_minutes: cache holds only the 09:30-09:35 opening bar",
    "premarket TradingView scan / 09:25 universe freeze: no historical scan; backtest "
    "ranks the full prefiltered universe (paper selection)",
    "IEX vs SIP RVOL: cache is SIP; live RVOL is an IEX ratio",
    "allow_short: live is long_only; borrow/locate costs are not modelled",
    "min_adv14 / min_atr14: applied once at download time (prefilter floors), not by "
    "the engine",
    "rvol_min < 1.0 and top_n > 20: minute bars cached only for the RVOL>=1 top-40",
    "stop_atr_fraction: engine uses the fixed 0.10 in alt_orb.stop_reference_price",
    "feed and cost model (commission/slippage): data and cost assumptions, not rules",
    "stop_mode: not evaluated in R units — the stop defines 1R, so a different stop "
    "changes the unit the primary metric (expectancy_r) is measured in",
    "risk_per_trade, max_symbol_notional_pct, liquidity_cap_pct, min_quantity: not "
    "evaluated in R units — position sizing scales P&L, not R per trade (caps and "
    "minimums only drop or shrink trades)",
)

_NB_LEGACY: tuple[str, ...] = (
    "regime haircut VIX stress / alt-agi direction / alt-agi tail factors (orb_entry); no "
    "historical VIX or alt-agi records in the cache",
    "bear_regime_reduction (SPY<SMA200 half size): the prefilter cache has no sma200 "
    "column, so the engine never detects a bear regime (no-op over 2016-2023)",
    "macro_blackout: app.orb_utilities FOMC/CPI/NFP date sets only cover 2026-2027 "
    "(no-op over 2016-2023)",
    "entry_mode production_confirm_limit, confirm_seconds, entry_ttl_seconds, "
    "entry_retest_ttl_seconds, entry limit cap (OR_high + 0.025*ATR; live retest entries "
    "rest at that limit and never chase, ETF-floor market orders are sized at the worst "
    "plausible fill): engine models every entry as a stop at the OR boundary, filling "
    "at the bar open when it gaps through",
    "rs_filter / rs_tolerance and range_filter (or_range_min_pct, "
    "or_range_max_atr_multiple): not implemented in the engine",
    "include_etf_floor: backtest appends SPY/QQQ with forced RVOL 1.0; live ranks them by "
    "real RVOL inside the universe",
    "max_portfolio_risk, max_leverage / cash, daily_loss_limit_usd: the engine simulates "
    "each candidate's trade to completion before the next (no concurrent positions), so "
    "cumulative caps and intraday loss limits are not modelled",
)

_NB_LIVE_ENTRY: tuple[str, ...] = (
    "entry path (60s confirm, bounded limit OR_high + 0.025*ATR, 600s retest, 2 attempts), "
    "rs_filter / range_filter, ETF floor, macro_blackout (historical FOMC/CPI/NFP dates), "
    "SPY<SMA200 and VIXY-stress haircut, concurrent book / max_portfolio_risk / "
    "max_open_positions: modelled like live (backtest/live_entry.py) but order-path code, "
    "not tunable constants",
    "confirm_seconds: the 1-minute bar model supports only the live 60 s",
    "regime haircut alt-agi direction / tail factors and the 85% heavy-deployment "
    "haircut (orb_entry.compute_entry_size, active_paper): no historical alt-agi records "
    "(see fidelity gaps)",
    "daily_loss_limit_usd: no flatten model (see fidelity gaps)",
)
_NB_LIVE_ENTRY_BRACKETED: tuple[str, ...] = _NB_LIVE_ENTRY[:-2] + (
    "regime haircut alt-agi direction / tail factors and the 85% heavy-deployment "
    "haircut (orb_entry.compute_entry_size, active_paper): no historical alt-agi records; "
    "bracketed by agi_sizing off / max_haircut, not tunable",
    "daily_loss_limit_usd: modelled like live in production() (Settings "
    "ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD default; realized gross + unrealized P&L at every "
    "bar boundary, breach blocks entries, cancels resting orders and sells every position "
    "at the next bar open); a dollar risk policy, not a tunable rule",
)
_NB_BRACKETS: tuple[str, ...] = (
    "fidelity brackets (contract v1.6): every arm runs at the all-pessimistic corner "
    "amb=conservative|fill=through|exit=stop_first|agi=max_haircut and the all-optimistic "
    "corner amb=optimistic|fill=touch|exit=target_first|agi=off; experiments overriding "
    "profit_target_r, breakeven_at_r or eod_exit_min_before_close also run "
    "amb=conservative|fill=through|exit=target_first|agi=max_haircut. alt-agi accepts a "
    "verdict only when every corner agrees. Bracketed this way: intra-bar entry "
    "ambiguity and the 09:35:30 arming instant (amb), touch vs through limit fills "
    "(fill), stop/target/breakeven/daily-loss-mark order inside a bar (exit), alt-agi "
    "active_paper sizing (agi). Mixed combinations are not enumerated",
    "account scale: every arm is sized at the live paper account equity pinned at the "
    "experiment's primary run (api pod GET /api/v1/live/account), compounding off; "
    "replications reuse the pin (the equity is part of baseline_digest). Accepted "
    "residual: live equity drift after the pin, bounded by the $500 daily loss limit per "
    "session and identical in both arms",
    "accepted limitation — partial limit fills: not modelled; a fill in 'through' mode "
    "means price traded past the limit, and size is capped at 1% of the opening-range "
    "volume, while R per trade does not depend on the filled quantity",
)
_NB_NO_DEAD_ZONE = (
    "dead_zone: the live-parity entry path has no dead-zone gate (live removed it "
    "2026-12-01), so a dead_zone override would not change the variant"
)

_NB_AMBIGUITY: tuple[str, ...] = (
    "intra-bar entry ambiguity (crossing / 60 s confirmation inside one 1-min bar): not "
    "resolvable from bars; every arm runs under ambiguity_mode conservative AND optimistic "
    "and alt-agi accepts a verdict only when both readings agree (contract v1.5). The two "
    "readings bracket each ambiguous bar; they do not enumerate mixed per-bar truths",
    "accepted limitation — cost model: identical commission/fee/slippage assumptions in "
    "both arms of a paired comparison",
)


def not_backtestable(features: EngineFeatures | None = None) -> tuple[str, ...]:
    f = features or _pkg.engine_features()
    if f.live_entry:
        out = _NB_COMMON + (_NB_LIVE_ENTRY_BRACKETED if f.fidelity_brackets
                            else _NB_LIVE_ENTRY)
    else:
        out = _NB_COMMON + _NB_LEGACY
    if not f.dead_zone_modelled:
        out += (_NB_NO_DEAD_ZONE,)
    if f.fidelity_brackets:
        out += _NB_BRACKETS + _NB_AMBIGUITY[1:]
    elif f.ambiguity_mode:
        out += _NB_AMBIGUITY
    return out


# ---------------------------------------------------------------------------
# Fidelity: baseline (production() preset) vs live worker mismatches
# ---------------------------------------------------------------------------
#
# Status is "matched" only when no gap remains. A difference is listed as a gap when it
# can bias the PAIRED R comparison between baseline and variant (it affects the two arms
# differently for some catalog override); differences shown not to (identical in both
# arms) are accepted limitations in not_backtestable instead.

# Closed by the live-parity entry path (alt-backend #54).
_GAPS_LEGACY: tuple[str, ...] = (
    "entry: backtest fills a stop at the OR boundary (bar open on a gap through); live "
    "uses a 60s confirm + bounded limit (OR_high + 0.025*ATR) and retest entries rest "
    "at that limit up to 600s, never chasing",
    "rs_filter / range_filter: True in production() but not applied by the engine; live "
    "applies the SPY relative-strength check and is_range_valid",
    "macro_blackout: FOMC/CPI/NFP date sets cover only 2026-2027, so the blackout never "
    "fires over the 2016-2023 cache",
    "bear_regime_reduction: prefilter cache has no sma200 column, so the SPY<SMA200 "
    "half-size haircut never applies",
    "risk sizing: backtest sizes from OR_high (worst entry); live sizes from entry_limit "
    "(OR_high + 0.025*ATR)",
    "ETF floor sizing: live sizes ETF market orders at the worst plausible fill (last + "
    "buffer); backtest sizes at OR_high",
)

# Remain on the live-parity entry path.
_GAPS_LIVE_ENTRY: tuple[str, ...] = (
    "limit fills: a limit fills whenever a 1-min bar's low touches it, in full; live "
    "fills depend on queue position and may be partial. Touch-only fills are adversely "
    "selected (price reached the limit and reversed), so the error correlates with the "
    "trade's outcome and differs between arms that take different entries",
    "OR finalization: live arms the crossing detector at 09:35:30 from the last trade's "
    "side; the backtest arms it at the 09:35 bar from its open and counts crossings in "
    "09:35:00-09:35:30, so first-minute entries differ from live and change the "
    "concurrent book every later sizing decision sees",
)

_GAP_NO_AMBIGUITY = (
    "intra-bar ambiguity: the engine has no ambiguity_mode, so ambiguous crossings / "
    "confirmations are resolved one way only and a verdict cannot be checked for "
    "robustness (alt-agi marks it provisional)"
)

# Both engines.
_GAPS_COMMON: tuple[str, ...] = (
    "daily loss limit: live blocks entries and flattens at -$500 session P&L "
    "(ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD default, realized + unrealized); production() "
    "keeps daily_loss_limit_usd=None, so losing days are not truncated — path-dependent, "
    "it binds differently for arms with different trades or exits",
    "exit intra-bar ordering: stop and target in the same bar → stop; breakeven trigger "
    "and stop in the same bar are resolved in a fixed order (trigger on the bar high, "
    "live checks the bid); ambiguity_mode covers entries only, so profit_target_r / "
    "breakeven_at_r variants carry a one-sided bias against a stop-or-EOD baseline",
    "universe: no historical TradingView premarket scan (live ranks ~30 premarket names, "
    "the backtest the full prefiltered universe, where the SPY/QQQ floor rarely reaches "
    "the top 20), SIP instead of the live IEX RVOL/stream, no max_names_per_sector cap — "
    "selection overrides (rvol_min, top_n, min_open_price) act on a different population "
    "than live",
    "alt-agi sizing: live active_paper applies the alt-agi direction / tail factors and the "
    "85% heavy-deployment haircut in compute_entry_size; the backtest passes "
    "gate_active=False, so quantities, min-quantity drops and portfolio-cap binding differ",
)


# v1.6 engine (fidelity brackets). Every difference above is now either bracketed (see
# BRACKET_DIMS: limit fills, 09:35:30 arming, exit intra-bar order, alt-agi sizing) or
# modelled (daily loss limit). What remains, and the parameters whose PAIRED comparison
# it can bias (strict: a gap that could bias it blocks the parameter):
#
# * universe_selection — no historical premarket TradingView scan (live freezes the top-N
#   out of ~30 premarket names, the backtest out of the full prefiltered universe), SIP
#   instead of IEX RVOL, no max_names_per_sector cap, ETF floor ranked differently. These
#   decide WHICH names are candidates. rvol_min / top_n / min_open_price change the
#   candidate set itself, and the names they add or drop are drawn from a different
#   population than live's (e.g. top_n 10 vs 20 differ in ranks 11-20 of the full
#   universe, not of the premarket list), so the measured delta is the delta on the wrong
#   marginal names -> blocks those three. Exit / timing parameters act on the same
#   candidate set in both arms; the population changes which trades the effect is averaged
#   over (external validity), not the pairing, so they are not blocked by it.
#
# * account scale -> modelled (not a gap): the runner sizes every arm at the live paper
#   account equity, pinned per experiment at its primary run (the api pod's read-only
#   GET /api/v1/live/account — the same Alpaca account equity live sizes from; no capital
#   ceiling is configured, so effective_equity = account equity), with compounding off, so
#   the absolute-dollar/share limits (-$500 daily loss, 5-share minimum, 1%-of-OR-volume
#   cap) bind relative to live's real size. Residual (accepted, identical in both arms):
#   the live equity drifts after the pin by the live P&L since then, at most the $500 daily
#   loss limit per session (0.5% of a $100k account), and within a session the backtest
#   book is marked like live (equity_start + realized + unrealized).
#   Before: it affected "all" (every parameter changes the dollar path those limits see).
#
# * 09:35:30 OR finalization -> bracketed by amb (not a gap). alt-agi active_paper sizing
#   -> bracketed by agi (it would otherwise affect "all": it changes quantities and so the
#   dollar loss limit, the 5-share minimum and the portfolio-risk / notional caps).
#   Re-verified against the deployed config (rrbanda/alt-infra kube/configmap.yaml): ALT_AGI_CONSUMER_MODE=
#   active_paper with every alt-agi lever active (ALT_AGI_LEVERS_DISABLED=""), each floored
#   at the minimum quantity. Live sizes therefore lie between "off" (factor 1) and
#   "max_haircut" (doubtful ×0.5, direction/tail at the 0.5 regime floor, the 85%
#   heavy-deployment haircut; predicted-return scaling >= 0.8 sits inside that range,
#   all with the same min-quantity floor) — exactly the off / max_haircut bracket. Live keeps
#   ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD=500 (= the code default production() reads) and sets
#   no capital ceiling (effective_equity = account equity).
#
# * research_only (derived from PROMOTION_MAP): params whose live behaviour is not a
#   constant a promotion could edit (profit_target_r: live has no take-profit leg; rvol_min:
#   threshold shared with the unmodelled premarket scan) — a PROMOTABLE verdict could never
#   become a PR, and the backtest models behaviour live does not have.
#
# Hence fidelity_ok: entry_cutoff_min_before_close, eod_exit_min_before_close,
# breakeven_at_r. Not ok: rvol_min, top_n, min_open_price (universe), profit_target_r
# (research_only).

_GAPS_BRACKETED: tuple[tuple[str, str, Any], ...] = (
    ("universe_selection",
     "universe: no historical TradingView premarket scan (live ranks ~30 premarket names, "
     "the backtest the full prefiltered universe), SIP instead of the live IEX RVOL, no "
     "max_names_per_sector cap, ETF floor ranked differently — selection overrides "
     "(rvol_min, top_n, min_open_price) add or drop names from a different population "
     "than live, so their paired delta is measured on the wrong marginal names",
     ("rvol_min", "top_n", "min_open_price")),
)


def _legacy_gap_dicts(texts: tuple[str, ...]) -> list[dict[str, Any]]:
    """Pre-v1.6 engines: every gap is unbracketed and treated as affecting all params."""
    return [{"id": f"gap-{i + 1}", "description": t, "affects": "all"}
            for i, t in enumerate(texts)]


def _research_only_gap(active: set[str]) -> dict[str, Any] | None:
    """Params with no live counterpart a promotion could edit (PROMOTION_MAP unmapped):
    the backtest models something live does not do (e.g. a take-profit leg — live
    exit_rule is stop_or_eod, alt_orb RULE_MANIFEST), so a verdict can never become a
    promotion PR. They are research-only: fidelity_ok=false -> always provisional."""
    names = [s.name for s in PARAM_SPECS
             if s.name in active and PROMOTION_MAP[s.name].unmapped_reason]
    if not names:
        return None
    why = "; ".join(f"{n}: {PROMOTION_MAP[n].unmapped_reason}" for n in names)
    return {"id": "research_only",
            "description": ("research-only (no live code path a promotion could set, so "
                            "the backtest models behaviour live does not have and no "
                            "verdict can become a PR): " + why)[:1000],
            "affects": names}


def fidelity_gaps(features: EngineFeatures | None = None) -> list[dict[str, Any]]:
    """Unbracketed engine-vs-live gaps, contract v1.6 shape {id, description, affects}."""
    f = features or _pkg.engine_features()
    if not f.live_entry:
        return _legacy_gap_dicts(_GAPS_LEGACY + _GAPS_COMMON)
    if not f.fidelity_brackets:
        return _legacy_gap_dicts(
            _GAPS_LIVE_ENTRY + (() if f.ambiguity_mode else (_GAP_NO_AMBIGUITY,))
            + _GAPS_COMMON)
    active = {s.name for s in active_specs(f)}
    out: list[dict[str, Any]] = []
    for gid, text, affects in _GAPS_BRACKETED:
        aff: Any = affects if affects == "all" else [n for n in affects if n in active]
        out.append({"id": gid, "description": text, "affects": aff})
    ro = _research_only_gap(active)
    if ro is not None:
        out.append(ro)
    pb = _promoted_playbook_gap(active)
    if pb is not None:
        out.append(pb)
    return out


def _promoted_playbook_gap(active: set[str]) -> dict[str, Any] | None:
    """Live applies promoted regime playbooks (RULE_MANIFEST["regime_playbooks"], first
    matching condition per session); the backtest preset does not model them. Once one is
    promoted, every arm's baseline differs from live on those regime sessions for the
    playbook parameters, so they are no longer fidelity_ok."""
    # lazy: playbooks imports this module (playbook_params needs fidelity)
    from backtest.experiment_catalog.playbooks import PLAYBOOK_PARAMS  # noqa: PLC0415

    try:
        from app.research.alt_orb import RULE_MANIFEST  # noqa: PLC0415
        books = RULE_MANIFEST.get("regime_playbooks", ({},))[0]
    except Exception:  # noqa: BLE001 — no live manifest → nothing promoted
        return None
    if not books:
        return None
    return {"id": "promoted_playbooks",
            "description": ("live applies promoted regime playbooks "
                            f"({', '.join(sorted(books))}; first matching condition per session) "
                            "that the backtest preset does not model: on those regime sessions "
                            "the baseline differs from live for the playbook parameters")[:1000],
            "affects": [p for p in PLAYBOOK_PARAMS if p in active]}


def fidelity(features: EngineFeatures | None = None) -> dict[str, Any]:
    gaps = _pkg.fidelity_gaps(features)
    return {"status": "partial" if gaps else "matched", "gaps": gaps}


def param_fidelity_ok(name: str, fid: dict[str, Any]) -> bool:
    """v1.6: True iff no unbracketed gap affects the parameter."""
    return not any(g["affects"] == "all" or name in g["affects"] for g in fid["gaps"])
