"""Backtest configuration dataclasses.

All defaults equal the **paper** (Zarattini et al. 2024, SSRN 4729284) ruleset.
Production values are in the ``production()`` preset, built exclusively from
``app.research.alt_orb.RULE_MANIFEST`` and ``app.research.orb_portfolio``
constants so it stays in sync with the live code automatically.

Allowed production imports (spec §4.2 — read-only, no DB / network at import):
  app.research.alt_orb.RULE_MANIFEST
  app.research.orb_portfolio.{RISK_PER_TRADE, MAX_PORTFOLIO_RISK,
      MAX_SYMBOL_NOTIONAL, LIQUIDITY_CAP_PCT, COST_RESERVE_PER_SHARE}
  app.orb_entry._MIN_QUANTITY (and, in the engine, the pure compute_entry_size)
  app.config.Settings field defaults ALTOGUARDA_ORB_MAX_OPEN_POSITIONS and
  ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD (code defaults, not env)
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _decimal_default(obj: Any) -> str:
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, date):
        return obj.isoformat()
    raise TypeError(f"not serialisable: {type(obj)}")


def config_hash(cfg: RunConfig) -> str:
    """Stable SHA-256 of a RunConfig, hex-encoded. The playbook fields are hashed only
    when a playbook is set, so every playbook-free config keeps its pre-playbook hash."""
    doc = asdict(cfg)
    if not cfg.playbook_when:
        doc.pop("playbook_when", None)
        doc.pop("playbook_set", None)
    blob = json.dumps(doc, default=_decimal_default, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


# ---------------------------------------------------------------------------
# Sub-configs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CostModel:
    # $0.0035/share commission — paper assumption (VERIFY from PDF §costs section)
    commission_per_share: Decimal = Decimal("0.0035")
    commission_min_per_order: Decimal = Decimal("0.35")
    # SEC fee on sell notional; rate as of 2024-01; varies by year — single value documented here
    sec_fee_rate: Decimal = Decimal("0.0000278")
    taf_per_share_sold: Decimal = Decimal("0.000166")
    taf_max_per_trade: Decimal = Decimal("8.30")
    slippage_ticks_entry: int = 1   # added to stop-entry / market fills
    slippage_ticks_exit: int = 1    # subtracted from stop / market exit fills
    slippage_bps_extra: Decimal = Decimal("0")  # optional proportional slippage
    # Flat $/share adverse slippage per side, applied to fill prices on top of ticks
    # (variants CLI default 0.01). 0 keeps paper/parity runs unchanged.
    slippage_per_share: Decimal = Decimal("0")


#: What the live system actually pays at Alpaca: no commission, regulatory fees only.
ALPACA_COSTS = CostModel(commission_per_share=Decimal("0"), commission_min_per_order=Decimal("0"))


@dataclass(frozen=True)
class StrategyParams:
    # ── universe / ranking ───────────────────────────────────────────────────
    min_open_price: Decimal = Decimal("5")
    min_adv14: int = 1_000_000
    min_atr14: Decimal = Decimal("0.50")
    rvol_min: Decimal = Decimal("1.0")
    top_n: int = 20
    universe_mode: str = "full"          # "full" | "production_approx"
    include_etf_floor: bool = False      # production appends SPY/QQQ (RVOL-exempt, real RVOL)
    exclude_etfs: bool = False

    # ── direction ────────────────────────────────────────────────────────────
    allow_long: bool = True
    allow_short: bool = True             # paper trades both directions

    # ── entry ────────────────────────────────────────────────────────────────
    entry_mode: str = "stop_at_or"       # "stop_at_or" | "production_confirm_limit"
    confirm_seconds: int = 60            # production only
    # production only: intra-bar ambiguity resolution for crossings and confirmations,
    # "conservative" (ambiguous = no crossing / close decides) | "optimistic"
    # (ambiguous = crossing at the level / confirmation passes). See backtest/live_entry.py.
    ambiguity_mode: str = "conservative"
    # contract v1.6 fidelity brackets (backtest/fills.py): limit orders fill on a "touch"
    # of the limit or only when price trades "through" it by >= 1 tick; intra-bar order of
    # adverse vs favourable extremes for exits ("stop_first" | "target_first", also the
    # breakeven trigger and the daily-loss mark); "touch" / "stop_first" = historical
    # behaviour. Production only: agi_sizing "off" (gate inactive) | "max_haircut"
    # (alt-agi active_paper factors at their floor, see engine._run_day_production).
    fill_mode: str = "touch"
    exit_order: str = "stop_first"
    agi_sizing: str = "off"
    entry_ttl_seconds: int = 60          # production only
    retest_ttl_seconds: int = 600        # production only
    rs_filter: bool = False              # production relative-strength vs SPY
    rs_tolerance: Decimal = Decimal("0.005")
    range_filter: bool = False           # production is_range_valid gate
    dead_zone: tuple[str, str] | None = None   # e.g. ("10:00", "10:30")
    entry_cutoff_min_before_close: int = 0     # paper: entries allowed until close

    # ── exits ────────────────────────────────────────────────────────────────
    stop_mode: str = "or_low"             # "atr_fraction" | "or_low" — paper uses OR boundary
    stop_atr_fraction: Decimal = Decimal("0.10")
    profit_target_r: Decimal | None = None     # production: None (exit_rule=stop_or_eod)
    breakeven_at_r: Decimal | None = None      # currently dead in production
    eod_exit_min_before_close: int = 0         # paper exits at close; production 15

    # ── sizing ───────────────────────────────────────────────────────────────
    risk_per_trade: Decimal = Decimal("0.01")  # 1% of equity (paper)
    max_leverage: Decimal = Decimal("4")
    max_portfolio_risk: Decimal | None = None      # production: 0.02
    max_symbol_notional_pct: Decimal | None = None # production: 0.10
    liquidity_cap_pct: Decimal | None = None       # production: 0.01 of OR volume
    cost_reserve_per_share: Decimal = Decimal("0") # production: 0.01
    daily_loss_limit_usd: Decimal | None = None
    min_quantity: int = 1                  # production: 5
    max_open_positions: int | None = None  # production: ALTOGUARDA_ORB_MAX_OPEN_POSITIONS

    # ── regime filters ──────────────────────────────────────────────────────
    macro_blackout: bool = False           # skip FOMC/CPI/NFP release days
    bear_regime_reduction: bool = False    # SPY < SMA200 → half position size
    vix_stress_reduction: bool = False     # VIXY daily move > 5% → half size (min'd w/ bear)

    # ── data ─────────────────────────────────────────────────────────────────
    feed: str = "sip"


@dataclass(frozen=True)
class RunConfig:
    name: str
    start: date
    end: date
    initial_equity: Decimal = Decimal("100000")
    # True: size off the running simulated equity (paper compounds — VERIFY); False: size
    # every session off initial_equity (experiment runner: the pinned live account equity)
    compounding: bool = True
    params: StrategyParams = field(default_factory=StrategyParams)
    costs: CostModel = field(default_factory=CostModel)
    # Regime playbook (experiment catalog "playbook"): on sessions where the regime
    # condition ``playbook_when`` (backtest/regime.CONDITIONS) holds, the StrategyParams
    # fields in ``playbook_set`` replace ``params``; every other session uses ``params``.
    playbook_when: str | None = None
    playbook_set: tuple[tuple[str, Any], ...] = ()


# ---------------------------------------------------------------------------
# Presets
# ---------------------------------------------------------------------------


def paper(
    name: str = "paper",
    start: date = date(2016, 1, 4),
    end: date = date(2023, 2, 28),
) -> RunConfig:
    """Paper-ruleset preset — all values match Zarattini et al. 2024 as understood.

    VERIFY values marked in §7.1 of the spec against the actual PDF before stage-2 runs.
    Defaults in StrategyParams already equal the paper; this preset exists so stage-3
    ablation has a named, versioned baseline.
    """
    return RunConfig(
        name=name,
        start=start,
        end=end,
        initial_equity=Decimal("100000"),
        compounding=True,
        params=StrategyParams(),
        costs=CostModel(),
    )


def production(
    name: str = "production",
    start: date = date(2016, 1, 4),
    end: date = date(2023, 2, 28),
) -> RunConfig:
    """Production-ruleset preset.

    Values are derived **exclusively** from RULE_MANIFEST and orb_portfolio constants
    so this preset stays in sync with the live code automatically.
    Hard rule: do not retype numbers here — always read them from the source.
    """
    # Deferred import — no DB / network at module import time (spec §1.2)
    from app import orb_entry  # noqa: PLC0415
    from app.config import Settings  # noqa: PLC0415
    from app.research import alt_orb, orb_portfolio  # noqa: PLC0415

    rm = alt_orb.RULE_MANIFEST
    # live daily loss limit (orb_signal._check_daily_loss_limit reads the same setting):
    # code default, "NONE" = unlimited. The engine models the entry block + flatten.
    _dll = str(Settings.model_fields["ALTOGUARDA_ORB_MAX_DAILY_LOSS_USD"].default).strip()
    daily_loss_limit = None if not _dll or _dll.upper() == "NONE" else abs(Decimal(_dll))

    params = StrategyParams(
        # universe
        min_open_price=Decimal(str(rm["universe_price_min"][0])),
        min_adv14=int(rm["universe_adv_min_shares"][0]),
        min_atr14=Decimal(str(rm["universe_atr_min"][0])),
        rvol_min=Decimal(str(rm["rvol_threshold"][0])),
        top_n=int(rm["candidate_count"][0]),
        include_etf_floor=True,
        exclude_etfs=False,
        # direction: production is long-only per RULE_MANIFEST
        allow_long=True,
        allow_short=(rm["direction"][0] != "long_only"),
        # entry
        entry_mode="production_confirm_limit",
        confirm_seconds=int(rm["candle_confirm_seconds"][0]),
        entry_ttl_seconds=int(rm["entry_ttl_seconds"][0]),
        retest_ttl_seconds=int(rm["entry_retest_ttl_seconds"][0]),
        rs_filter=True,
        # TODO(live-parity): read a module-level _RS_TOLERANCE once it is lifted into
        # app/orb_entry.py with a pure helper (see backtest/live_entry.relative_weakness).
        # _RS_TOLERANCE is a local constant inside orb_entry._check_relative_strength;
        # tests/backtest/test_live_parity.py pins this value against the live coroutine.
        rs_tolerance=Decimal("0.005"),
        range_filter=True,
        entry_cutoff_min_before_close=int(rm["entry_cutoff_min_before_close"][0]),
        # exits — live system uses OR-low stop (orb_or_collection.py:94 → stop_at_or_low)
        # and NO profit target: RULE_MANIFEST["exit_rule"] = "stop_or_eod" (hold to EOD).
        # No entry dead zone (removed from live 2026-12-01); breakeven per RULE_MANIFEST.
        stop_mode="or_low",
        profit_target_r=None,  # RULE_MANIFEST["exit_rule"] == "stop_or_eod"
        breakeven_at_r=(
            None if rm["breakeven_at_r"][0] is None else Decimal(str(rm["breakeven_at_r"][0]))
        ),
        dead_zone=None,
        eod_exit_min_before_close=int(rm["eod_liquidation_min_before_close"][0]),
        # sizing — read from orb_portfolio module constants
        risk_per_trade=orb_portfolio.RISK_PER_TRADE,
        max_leverage=Decimal("1"),
        max_portfolio_risk=orb_portfolio.MAX_PORTFOLIO_RISK,
        max_symbol_notional_pct=orb_portfolio.MAX_SYMBOL_NOTIONAL,
        liquidity_cap_pct=orb_portfolio.LIQUIDITY_CAP_PCT,
        cost_reserve_per_share=orb_portfolio.COST_RESERVE_PER_SHARE,
        daily_loss_limit_usd=daily_loss_limit,
        min_quantity=orb_entry._MIN_QUANTITY,
        max_open_positions=int(
            Settings.model_fields["ALTOGUARDA_ORB_MAX_OPEN_POSITIONS"].default
        ),
        macro_blackout=True,
        bear_regime_reduction=True,
        vix_stress_reduction=True,
        feed="sip",
    )
    return RunConfig(
        name=name,
        start=start,
        end=end,
        initial_equity=Decimal("100000"),
        compounding=True,
        params=params,
        # Alpaca charges no commission on US equities; regulatory fees (SEC, TAF) and
        # slippage still apply. The paper() preset keeps the paper's $0.0035/share.
        costs=ALPACA_COSTS,
    )
