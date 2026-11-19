"""Offline single-event runner. Input: decision packet plus subsequent bid/ask quote tape."""

import json
import sys
from datetime import UTC, datetime
from decimal import Decimal

from nautilus_trader.backtest.engine import BacktestEngine
from nautilus_trader.backtest.models import FixedFeeModel
from nautilus_trader.config import BacktestEngineConfig, LoggingConfig
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.data import QuoteTick
from nautilus_trader.model.enums import AccountType, OmsType, OrderSide
from nautilus_trader.model.objects import Money
from nautilus_trader.test_kit.providers import TestInstrumentProvider
from nautilus_trader.trading.strategy import Strategy
from pydantic import AwareDatetime, Field

from app.research.decisions import Amount, Frozen, Trading, evaluate


class Tick(Frozen):
    at: AwareDatetime
    bid: Amount
    ask: Amount
    depth: int = Field(ge=1, le=10**7)


def nanos(at):
    elapsed = at.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
    return (elapsed.days * 86400_000000 + elapsed.seconds * 1000000 + elapsed.microseconds) * 1000


def run(packet: Trading, ticks: list[Tick]):
    if not ticks or ticks[0].at != packet.asOf or Decimal(ticks[0].ask) != Decimal(packet.ask):
        raise ValueError("The first quote must match the decision observation")
    if any(a.at >= b.at for a, b in zip(ticks, ticks[1:])):
        raise ValueError("Quote timestamps must strictly increase")
    inst = TestInstrumentProvider.equity(symbol=packet.instrument, venue="XNAS")
    engine = BacktestEngine(
        config=BacktestEngineConfig(logging=LoggingConfig(bypass_logging=True), run_analysis=False)
    )

    class Replay(Strategy):
        def __init__(self):
            super().__init__()
            self.verdict = None
            self.sent = False
            self.fills = []

        def on_start(self):
            self.subscribe_quote_ticks(inst.id)

        def on_quote_tick(self, tick):
            if self.verdict is None:
                if self.clock.timestamp_ns() != nanos(packet.asOf):
                    raise ValueError("Decision clock mismatch")
                self.verdict = evaluate(packet)
                return
            r = self.verdict["result"]
            if (
                not self.sent
                and r["outcome"] == "SIZED_SCENARIO"
                and tick.ts_event < nanos(packet.nextCloseAt)
            ):
                self.sent = True
                self.submit_order(
                    self.order_factory.limit(
                        inst.id,
                        OrderSide.BUY,
                        inst.make_qty(r["units"]),
                        inst.make_price(r["evidence"]["entryLimit"]),
                        time_in_force=TimeInForce.DAY,
                    )
                )

        def on_order_filled(self, event):
            self.fills.append(
                dict(
                    side=event.order_side.name,
                    units=str(event.last_qty),
                    price=str(event.last_px),
                    atNs=str(event.ts_event),
                    feeUsd=str(event.commission.as_decimal()),
                )
            )
            if event.order_side == OrderSide.BUY:
                self.submit_order(
                    self.order_factory.stop_market(
                        inst.id,
                        OrderSide.SELL,
                        event.last_qty,
                        inst.make_price(self.verdict["result"]["evidence"]["stop"]),
                        time_in_force=TimeInForce.GTC,
                    )
                )

    from nautilus_trader.model.enums import TimeInForce

    try:
        fee = Decimal(packet.book.roundTripFeeReserveUsd) / 2
        if fee != fee.quantize(Decimal(".01")):
            raise ValueError("Simulation fee per order must be an exact cent amount")
        engine.add_venue(
            inst.id.venue,
            OmsType.NETTING,
            AccountType.CASH,
            [Money(Decimal(packet.book.settledUnreservedCash), USD)],
            base_currency=USD,
            fee_model=FixedFeeModel(Money(fee, USD)) if fee else None,
        )
        engine.add_instrument(inst)
        quotes = []
        for t in ticks:
            bid, ask = Decimal(t.bid), Decimal(t.ask)
            if not 0 < bid <= ask or any(x != x.quantize(Decimal(".01")) for x in (bid, ask)):
                raise ValueError("A valid cent-denominated bid/ask is required")
            at = nanos(t.at)
            quotes.append(
                QuoteTick(
                    inst.id,
                    inst.make_price(bid),
                    inst.make_price(ask),
                    inst.make_qty(t.depth),
                    inst.make_qty(t.depth),
                    at,
                    at,
                )
            )
        engine.add_data(quotes)
        algo = Replay()
        engine.add_strategy(algo)
        engine.run()
        balances = engine.portfolio.account(inst.id.venue)
        cash = balances.balance_total(USD).as_decimal()
        units = sum(
            (Decimal(f["units"]) * (1 if f["side"] == "BUY" else -1) for f in algo.fills),
            Decimal(0),
        )
        return dict(
            evidenceKind="SYNTHETIC_NAUTILUS_SIMULATION",
            decision=algo.verdict,
            fills=algo.fills,
            endingUnits=str(units),
            endingCashUsd=str(cash),
            netRealizedUsd=str(cash - Decimal(packet.book.settledUnreservedCash))
            if algo.fills and not units
            else None,
        )
    finally:
        engine.dispose()


if __name__ == "__main__":
    with open(sys.argv[1]) as f:
        packet = Trading.model_validate_json(f.read())
    with open(sys.argv[2]) as f:
        tape = [Tick.model_validate(x) for x in json.load(f)]
    print(json.dumps(run(packet, tape), indent=2))
