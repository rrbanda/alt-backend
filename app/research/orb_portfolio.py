"""ALT-ORB-01 multi-stock portfolio sizing — pure math, no DB, no broker.

Six mandatory quantity constraints per mandate §12.  All arithmetic uses
Decimal with precision 60; quantities are always floored (never rounded up).
"""

from __future__ import annotations

from decimal import ROUND_DOWN, Decimal, localcontext
from typing import NamedTuple

# ── Strategy constants (ALT_ADAPTATION unless noted) ────────────────────────
RISK_PER_TRADE = Decimal("0.0025")  # 0.25% of equity per trade
MAX_PORTFOLIO_RISK = Decimal("0.02")  # 2.0% max aggregate planned stop-risk
MAX_SYMBOL_NOTIONAL = Decimal(
    "0.10"
)  # 10% of equity per symbol (reduced from 20% — intraday concentration limit)
LIQUIDITY_CAP_PCT = Decimal("0.01")  # 1% of OR 5-min share volume
COST_RESERVE_PER_SHARE = Decimal("0.01")  # conservative slippage/cost reserve
FIXED_ENTRY_COST = Decimal("0.00")  # Alpaca paper: zero commission


class AllocationResult(NamedTuple):
    quantity: int
    binding_constraint: str
    q_trade: int
    q_portfolio: int
    q_cash: int
    q_symbol: int
    q_gross: int
    q_liquidity: int
    rshare: Decimal
    effective_equity: Decimal


# ── Individual constraint functions ─────────────────────────────────────────


def effective_equity(
    actual_equity: Decimal, capital_ceiling: str | Decimal | None = "ACCOUNT_EQUITY"
) -> Decimal:
    """Return the equity to size against: min(actual, ceiling) or actual if ceiling is ACCOUNT_EQUITY."""  # noqa: E501
    with localcontext() as ctx:
        ctx.prec = 60
        eq = Decimal(actual_equity)
        if eq <= 0:
            raise ValueError(f"actual_equity must be positive, got {eq}")
        if capital_ceiling is None or capital_ceiling == "ACCOUNT_EQUITY":
            return eq
        ceiling = Decimal(str(capital_ceiling))
        if ceiling <= 0:
            raise ValueError(f"capital_ceiling must be positive, got {ceiling}")
        return min(eq, ceiling)


def risk_per_share(worst_entry: Decimal, stop_price: Decimal) -> Decimal:
    """Planned risk per share: (entry - stop) + cost reserve. Must be > 0."""
    with localcontext() as ctx:
        ctx.prec = 60
        rshare = Decimal(worst_entry) - Decimal(stop_price) + COST_RESERVE_PER_SHARE
        if rshare <= 0:
            raise ValueError(
                f"risk_per_share <= 0: entry={worst_entry} stop={stop_price} "
                f"reserve={COST_RESERVE_PER_SHARE} → rshare={rshare}. "
                "Stop must be below entry minus cost reserve."
            )
        return rshare


def q_trade(equity: Decimal, rshare: Decimal) -> int:
    """Max shares from single-trade risk budget (0.25% of equity)."""
    with localcontext() as ctx:
        ctx.prec = 60
        eq = Decimal(equity)
        rs = Decimal(rshare)
        if eq <= 0 or rs <= 0:
            return 0
        budget = RISK_PER_TRADE * eq
        return int((budget / rs).to_integral_value(rounding=ROUND_DOWN))


def q_portfolio(equity: Decimal, open_risk_usd: Decimal, rshare: Decimal) -> int:
    """Max shares from remaining portfolio risk budget (2% of equity minus open risk)."""
    with localcontext() as ctx:
        ctx.prec = 60
        eq = Decimal(equity)
        rs = Decimal(rshare)
        if rs <= 0:
            return 0
        remaining = MAX_PORTFOLIO_RISK * eq - Decimal(open_risk_usd)
        if remaining <= 0:
            return 0
        return int((remaining / rs).to_integral_value(rounding=ROUND_DOWN))


def q_cash(cash_free: Decimal, worst_entry_price: Decimal) -> int:
    """Max shares from available unleveraged cash."""
    with localcontext() as ctx:
        ctx.prec = 60
        available = Decimal(cash_free) - FIXED_ENTRY_COST
        if available <= 0:
            return 0
        cost_per_share = Decimal(worst_entry_price) + COST_RESERVE_PER_SHARE
        if cost_per_share <= 0:
            return 0
        return int((available / cost_per_share).to_integral_value(rounding=ROUND_DOWN))


def q_symbol(equity: Decimal, symbol_used_usd: Decimal, worst_entry_price: Decimal) -> int:
    """Max shares from per-symbol notional cap (20% of equity)."""
    with localcontext() as ctx:
        ctx.prec = 60
        p = Decimal(worst_entry_price)
        if p <= 0:
            return 0
        remaining = MAX_SYMBOL_NOTIONAL * Decimal(equity) - Decimal(symbol_used_usd)
        if remaining <= 0:
            return 0
        return int((remaining / p).to_integral_value(rounding=ROUND_DOWN))


def q_gross(equity: Decimal, gross_used_usd: Decimal, worst_entry_price: Decimal) -> int:
    """Max shares from gross notional cap (100% of equity, no leverage)."""
    with localcontext() as ctx:
        ctx.prec = 60
        p = Decimal(worst_entry_price)
        if p <= 0:
            return 0
        remaining = Decimal(equity) - Decimal(gross_used_usd)
        if remaining <= 0:
            return 0
        return int((remaining / p).to_integral_value(rounding=ROUND_DOWN))


def q_liquidity(or_volume: int) -> int:
    """Max shares from liquidity cap (1% of OR 5-min volume)."""
    if not or_volume or or_volume <= 0:
        return 0
    with localcontext() as ctx:
        ctx.prec = 60
        result = LIQUIDITY_CAP_PCT * Decimal(or_volume)
        return int(result.to_integral_value(rounding=ROUND_DOWN))


# ── Top-level allocation ─────────────────────────────────────────────────────


def allocate(
    *,
    equity: Decimal,
    cash_free: Decimal,
    open_risk_usd: Decimal,
    symbol_used_usd: Decimal,
    gross_used_usd: Decimal,
    worst_entry_price: Decimal,
    stop_price: Decimal,
    or_volume: int,
    capital_ceiling: str | Decimal | None = "ACCOUNT_EQUITY",
    broker_max: int | None = None,
    risk_budget_multiplier: Decimal = Decimal("1"),
) -> AllocationResult:
    """Compute all constraints and return the binding minimum.

    Parameters follow mandate §12 naming:
      equity                — reconciled broker equity (before ceiling)
      cash_free             — unleveraged available cash minus pending reservations
      open_risk_usd         — sum of risk_hold_usd from active ORB reservations
      symbol_used_usd       — existing notional for this symbol (positions + orders)
      gross_used_usd        — total gross notional of all strategy positions + orders + reservations
      worst_entry_price     — MaxEntryPrice from signal (OR high + 0.25×D)
      stop_price            — planned initial stop reference (worst_entry - 0.10×ATR14)
      or_volume             — opening-range 5-minute share volume
      capital_ceiling       — USD ceiling string, Decimal, or "ACCOUNT_EQUITY"
      broker_max            — broker-verified max order size (None = no additional cap)
      risk_budget_multiplier — scales ONLY the per-trade risk budget (q_trade constraint).
                              All other constraints (cash, liquidity, symbol, gross, portfolio)
                              use actual values. Default 1.0 exactly reproduces baseline.
                              EXPERIMENTAL — not a validated production parameter.
    """
    with localcontext() as ctx:
        ctx.prec = 60
        eff_eq = effective_equity(Decimal(equity), capital_ceiling)
        rshare = risk_per_share(Decimal(worst_entry_price), Decimal(stop_price))

        # Apply multiplier only to per-trade budget; all other constraints are unchanged
        _mult = Decimal(risk_budget_multiplier)
        qt = (
            int((RISK_PER_TRADE * _mult * eff_eq / rshare).to_integral_value(rounding=ROUND_DOWN))
            if _mult > 0
            else 0
        )
        qp = q_portfolio(eff_eq, Decimal(open_risk_usd), rshare)
        qc = q_cash(Decimal(cash_free), Decimal(worst_entry_price))
        qs = q_symbol(eff_eq, Decimal(symbol_used_usd), Decimal(worst_entry_price))
        qg = q_gross(eff_eq, Decimal(gross_used_usd), Decimal(worst_entry_price))
        ql = q_liquidity(or_volume)

        constraints: dict[str, int] = {
            "q_trade": qt,
            "q_portfolio": qp,
            "q_cash": qc,
            "q_symbol": qs,
            "q_gross": qg,
            "q_liquidity": ql,
        }
        if broker_max is not None:
            constraints["q_broker"] = int(broker_max)

        result = max(0, min(constraints.values()))

        if result == 0:
            # Find first binding constraint at zero (lowest non-negative value)
            binding = min(constraints, key=lambda k: constraints[k])
        else:
            binding = min(constraints, key=lambda k: constraints[k])

        return AllocationResult(
            quantity=result,
            binding_constraint=binding,
            q_trade=qt,
            q_portfolio=qp,
            q_cash=qc,
            q_symbol=qs,
            q_gross=qg,
            q_liquidity=ql,
            rshare=rshare,
            effective_equity=eff_eq,
        )


# ── Self-tests ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    D = Decimal
    PASS = 0
    FAIL = 0

    def check(label: str, got, expected) -> None:
        global PASS, FAIL
        if got == expected:
            print(f"  PASS  {label}")
            PASS += 1
        else:
            print(f"  FAIL  {label}: got {got!r}, expected {expected!r}")
            FAIL += 1

    print("=== orb_portfolio tests ===")

    # 1. Normal case — q_symbol is binding at $25k equity, $50 entry
    r = allocate(
        equity=D("25000"),
        cash_free=D("25000"),
        open_risk_usd=D("0"),
        symbol_used_usd=D("0"),
        gross_used_usd=D("0"),
        worst_entry_price=D("50.00"),
        stop_price=D("49.50"),
        or_volume=1_000_000,
    )
    # rshare = 50.00 - 49.50 + 0.01 = 0.51
    # q_trade = floor(0.0025 * 25000 / 0.51) = floor(122.5) = 122
    # q_symbol = floor(0.20 * 25000 / 50.00) = floor(100) = 100  ← binding
    # q_liquidity = floor(0.01 * 1_000_000) = 10000
    check("normal/q_symbol binding quantity", r.quantity, 100)
    check("normal/binding constraint", r.binding_constraint, "q_symbol")

    # 2. Portfolio risk exhausted — open_risk already at 2% of equity
    r2 = allocate(
        equity=D("25000"),
        cash_free=D("25000"),
        open_risk_usd=D("500"),
        symbol_used_usd=D("0"),
        gross_used_usd=D("0"),
        worst_entry_price=D("50.00"),
        stop_price=D("49.50"),
        or_volume=1_000_000,
    )
    # q_portfolio = floor(max(0, 0.02*25000 - 500) / 0.51) = floor(0 / 0.51) = 0
    check("portfolio_exhausted/quantity", r2.quantity, 0)
    check("portfolio_exhausted/binding", r2.binding_constraint, "q_portfolio")

    # 3. Cash exactly 0
    r3 = allocate(
        equity=D("25000"),
        cash_free=D("0"),
        open_risk_usd=D("0"),
        symbol_used_usd=D("0"),
        gross_used_usd=D("0"),
        worst_entry_price=D("50.00"),
        stop_price=D("49.50"),
        or_volume=1_000_000,
    )
    check("zero_cash/quantity", r3.quantity, 0)
    check("zero_cash/binding", r3.binding_constraint, "q_cash")

    # 4. Symbol at 20% limit — already holds 20% of equity in this symbol
    r4 = allocate(
        equity=D("25000"),
        cash_free=D("25000"),
        open_risk_usd=D("0"),
        symbol_used_usd=D("5000"),  # 20% of 25000
        gross_used_usd=D("0"),
        worst_entry_price=D("50.00"),
        stop_price=D("49.50"),
        or_volume=1_000_000,
    )
    check("symbol_at_cap/quantity", r4.quantity, 0)
    check("symbol_at_cap/binding", r4.binding_constraint, "q_symbol")

    # 5. Liquidity cap binding — tiny OR volume
    r5 = allocate(
        equity=D("100000"),
        cash_free=D("100000"),
        open_risk_usd=D("0"),
        symbol_used_usd=D("0"),
        gross_used_usd=D("0"),
        worst_entry_price=D("10.00"),
        stop_price=D("9.50"),
        or_volume=200,  # q_liquidity = floor(0.01 * 200) = 2
    )
    check("liquidity_binding/quantity", r5.quantity, 2)
    check("liquidity_binding/binding", r5.binding_constraint, "q_liquidity")

    # 6. Broker max binding
    r6 = allocate(
        equity=D("100000"),
        cash_free=D("100000"),
        open_risk_usd=D("0"),
        symbol_used_usd=D("0"),
        gross_used_usd=D("0"),
        worst_entry_price=D("10.00"),
        stop_price=D("9.00"),
        or_volume=1_000_000,
        broker_max=5,
    )
    check("broker_max/quantity", r6.quantity, 5)
    check("broker_max/binding", r6.binding_constraint, "q_broker")

    # 7. $10k equity
    r7 = allocate(
        equity=D("10000"),
        cash_free=D("10000"),
        open_risk_usd=D("0"),
        symbol_used_usd=D("0"),
        gross_used_usd=D("0"),
        worst_entry_price=D("20.00"),
        stop_price=D("19.00"),
        or_volume=500_000,
    )
    # rshare = 20 - 19 + 0.01 = 1.01
    # q_trade = floor(0.0025 * 10000 / 1.01) = floor(25 / 1.01) = floor(24.75) = 24
    check("10k_equity/q_trade", r7.q_trade, 24)
    check("10k_equity/quantity", r7.quantity, 24)

    # 8. $250k equity — gross notional binding when stock is expensive
    r8 = allocate(
        equity=D("250000"),
        cash_free=D("250000"),
        open_risk_usd=D("0"),
        symbol_used_usd=D("0"),
        gross_used_usd=D("240000"),
        worst_entry_price=D("100.00"),
        stop_price=D("95.00"),
        or_volume=1_000_000,
    )
    # q_gross = floor((250000 - 240000) / 100) = floor(100) = 100
    # q_symbol = floor(0.20 * 250000 / 100) = floor(500) = 500
    check("250k_gross_binding/q_gross", r8.q_gross, 100)
    check("250k_gross_binding/binding", r8.binding_constraint, "q_gross")

    # 9. effective_equity with ceiling
    eq = effective_equity(D("50000"), D("25000"))
    check("effective_equity/ceiling", eq, D("25000"))
    eq2 = effective_equity(D("15000"), "ACCOUNT_EQUITY")
    check("effective_equity/no_ceiling", eq2, D("15000"))

    # 10. risk_per_share negative stop raises
    try:
        risk_per_share(D("50.00"), D("51.00"))
        check("negative_rshare/raises", False, True)
    except ValueError:
        check("negative_rshare/raises", True, True)

    print(f"\n{PASS} passed, {FAIL} failed")
    if FAIL:
        raise SystemExit(1)
