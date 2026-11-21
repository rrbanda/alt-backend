from decimal import Decimal

from app.research.qualification_metrics import closed_trade_gates


def trade(pnl):
    return {"netPnlUsd": str(pnl), "initialRiskUsd": "2"}


def metrics(trades):
    return {m["name"]: m for m in closed_trade_gates(trades, "DEVELOPMENT")}


def test_gates_use_all_closed_trades_including_breakevens():
    result = metrics([trade(4)] * 35 + [trade(-2)] * 50 + [trade(0)] * 15)
    assert Decimal(result["net_expectancy"]["value"]) == Decimal(".20")
    assert result["net_expectancy"]["status"] == "PASS"
    assert result["win_rate"]["status"] == "FAIL"  # 35% equality fails strict test
    assert Decimal(result["profit_factor"]["value"]) == Decimal("1.4")
    assert result["profit_factor"]["status"] == "PASS"


def test_missing_sample_and_undefined_profit_factor_are_not_passes():
    assert metrics([trade(1)] * 99)["net_expectancy"]["value"] is None
    assert metrics([trade(1)] * 100)["profit_factor"]["status"] == "MISSING"
