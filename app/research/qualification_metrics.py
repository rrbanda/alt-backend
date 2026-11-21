"""DEC-15 close-trade gates for costed research windows (never a promotion grant)."""

from decimal import Decimal as D, localcontext
from fractions import Fraction


def closed_trade_gates(trades, phase):
    minimum = 100 if phase == "DEVELOPMENT" else 30
    n = len(trades)
    gates = []

    def add(name, value, threshold, comparator, unit):
        with localcontext() as ctx:
            ctx.prec = 80
            serial = (
                format((D(value.numerator) / D(value.denominator)).quantize(D("1e-18")), "f")
                if value is not None
                else None
            )
        passed = value is not None and (
            value >= Fraction(threshold) if comparator == "GE" else value > Fraction(threshold)
        )
        gates.append(
            dict(
                name=name,
                population=phase,
                value=serial,
                unit=unit,
                threshold=threshold,
                comparator=comparator,
                status="MISSING" if value is None else "PASS" if passed else "FAIL",
            )
        )

    add("closed_trades", Fraction(n), str(minimum), "GE", "trades")
    expectancy = win_rate = factor = None
    if n >= minimum:
        pnl = [Fraction(t["netPnlUsd"]) for t in trades]
        risk = [Fraction(t["initialRiskUsd"]) for t in trades]
        if any(r <= 0 for r in risk):
            raise ValueError("Closed trade requires positive initial risk")
        expectancy = sum(p / r for p, r in zip(pnl, risk, strict=True)) / n
        win_rate = Fraction(sum(p > 0 for p in pnl), n)
        losses = sum(-p for p in pnl if p < 0)
        factor = sum(p for p in pnl if p > 0) / losses if losses else None
    add("net_expectancy", expectancy, "0.15", "GT", "R")
    add("win_rate", win_rate, "0.35", "GT", "fraction")
    add("profit_factor", factor, "1.3", "GT", "ratio")
    return gates
