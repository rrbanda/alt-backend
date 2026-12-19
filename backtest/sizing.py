"""Parameterized position sizing for the backtest.

Implements ``allocate_params`` which mirrors ``orb_portfolio.allocate`` but reads
constraints from ``StrategyParams`` instead of module-level constants.

Parity guarantee: with production parameter values, ``allocate_params`` returns
the same quantity as ``orb_portfolio.allocate``. See ``tests/backtest/test_parity.py``.

Production constants for reference (from orb_portfolio.py):
  RISK_PER_TRADE       = 0.0025  (0.25%)
  MAX_PORTFOLIO_RISK   = 0.02    (2.0%)
  MAX_SYMBOL_NOTIONAL  = 0.10    (10%)
  LIQUIDITY_CAP_PCT    = 0.01    (1%)
  COST_RESERVE_PER_SHARE = 0.01
  max_leverage (implicit) = 1x via q_gross = equity - gross_used_usd
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal, localcontext

from backtest.config import StrategyParams


@dataclass
class SizingResult:
    quantity: int
    binding: str
    rshare: Decimal
    q_trade: int
    q_gross: int
    q_portfolio: int
    q_cash: int
    q_symbol: int
    q_liquidity: int


def allocate_params(
    params: StrategyParams,
    equity: Decimal,
    cash_free: Decimal,
    open_risk_usd: Decimal,
    symbol_used_usd: Decimal,
    gross_used_usd: Decimal,
    worst_entry_price: Decimal,
    stop_price: Decimal,
    or_volume: int,
    side: str = "long",
) -> SizingResult:
    """Parameterized allocation matching orb_portfolio.allocate logic.

    Constraints:
      q_trade     : floor(risk_per_trade * equity / rshare)
      q_gross     : floor((max_leverage * equity - gross_used_usd) / worst_entry)
      q_portfolio : floor((max_portfolio_risk * equity - open_risk_usd) / rshare) [optional]
      q_symbol    : floor((max_symbol_notional_pct * equity - sym_used_usd) / worst_entry)
                   [optional]
      q_liquidity : floor(liquidity_cap_pct * or_volume)  [optional]
      q_cash      : floor(cash_free / (worst_entry + cost_reserve))  [only when max_leverage==1]

    Result = max(0, min(all active constraints)).
    """
    with localcontext() as ctx:
        ctx.prec = 60

        eq = Decimal(equity)
        p = Decimal(worst_entry_price)
        s = Decimal(stop_price)
        reserve = Decimal(params.cost_reserve_per_share)

        # Risk per share is the distance to the stop on the losing side: below a long's
        # entry, above a short's. (p - s alone was negative for every short, so all 17.5k
        # short signals in the paper replication were refused as rshare_nonpositive.)
        # A stop on the wrong side still sizes to zero.
        distance = (p - s) if side == "long" else (s - p)
        rshare = distance + reserve if distance > 0 else Decimal("0")
        if rshare <= 0:
            return SizingResult(
                quantity=0, binding="rshare_nonpositive", rshare=rshare,
                q_trade=0, q_gross=0, q_portfolio=0, q_cash=0, q_symbol=0, q_liquidity=0,
            )

        # q_trade
        qt = int(
            (Decimal(params.risk_per_trade) * eq / rshare).to_integral_value(rounding=ROUND_DOWN)
        )

        # q_gross: max_leverage * equity - gross_used_usd / worst_entry
        gross_cap = Decimal(params.max_leverage) * eq - Decimal(gross_used_usd)
        if p > 0 and gross_cap > 0:
            qg = int((gross_cap / p).to_integral_value(rounding=ROUND_DOWN))
        else:
            qg = 0

        constraints: dict[str, int] = {
            "q_trade": qt,
            "q_gross": qg,
        }

        # q_portfolio (optional)
        if params.max_portfolio_risk is not None:
            remaining_risk = (
                Decimal(params.max_portfolio_risk) * eq - Decimal(open_risk_usd)
            )
            qp = (
                int((remaining_risk / rshare).to_integral_value(rounding=ROUND_DOWN))
                if remaining_risk > 0 else 0
            )
            constraints["q_portfolio"] = qp
        else:
            qp = 10_000_000

        # q_symbol (optional)
        if params.max_symbol_notional_pct is not None and p > 0:
            remaining_sym = (
                Decimal(params.max_symbol_notional_pct) * eq - Decimal(symbol_used_usd)
            )
            qs = (
                int((remaining_sym / p).to_integral_value(rounding=ROUND_DOWN))
                if remaining_sym > 0 else 0
            )
            constraints["q_symbol"] = qs
        else:
            qs = 10_000_000

        # q_liquidity (optional)
        if params.liquidity_cap_pct is not None and or_volume > 0:
            ql = int(
                (Decimal(params.liquidity_cap_pct) * Decimal(or_volume))
                .to_integral_value(rounding=ROUND_DOWN)
            )
            constraints["q_liquidity"] = ql
        else:
            ql = 10_000_000

        # q_cash: only when max_leverage == 1 (cash-only, no margin)
        if params.max_leverage == Decimal("1") and p > 0:
            cost_per_share = p + reserve
            qc = int(
                (Decimal(cash_free) / cost_per_share).to_integral_value(rounding=ROUND_DOWN)
            )
            constraints["q_cash"] = qc
        else:
            qc = 10_000_000

        result = max(0, min(constraints.values()))
        binding = min(constraints, key=lambda k: constraints[k])

    return SizingResult(
        quantity=result,
        binding=binding,
        rshare=rshare,
        q_trade=qt,
        q_gross=qg,
        q_portfolio=qp if params.max_portfolio_risk is not None else 10_000_000,
        q_cash=qc if params.max_leverage == Decimal("1") else 10_000_000,
        q_symbol=(
            qs if params.max_symbol_notional_pct is not None else 10_000_000
        ),
        q_liquidity=ql if params.liquidity_cap_pct is not None else 10_000_000,
    )
