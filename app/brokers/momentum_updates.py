"""Paper trade_updates are wakeups. REST owns all financial state transitions."""

import asyncio
import json

from app.brokers import alpaca_paper as paper
from app.config import settings
from app.services.native_equity import binding


class Wakeups:
    def __init__(self):
        self.connected = False
        self.generation = 0
        self.native = None
        self.event = asyncio.Event()

    def changed(self, connected, native=None):
        self.connected = connected
        self.native = native if connected else None
        self.generation += 1
        self.event.set()

    async def wait(self, seconds):
        try:
            await asyncio.wait_for(self.event.wait(), seconds)
        except TimeoutError:
            pass
        self.event.clear()


updates = Wakeups()


def existing_stream_account():
    from app.momentum_worker import RELEASES
    from app.services.bracket_certification import EXECUTION

    accounts = {
        native
        for (scope, native, mode), ref in RELEASES.items()
        if scope == settings.gate_scope and mode == EXECUTION and ref
    }
    return accounts.pop() if len(accounts) == 1 else None


async def listen(*, validation=False):
    from alpaca.trading.stream import TradingStream

    native = (
        binding()
        if settings.INSTALLATION_ID.startswith("momentum-native-")
        else existing_stream_account()
    )
    if validation:
        if (
            settings.TRADING_MODE != "PAPER"
            or not settings.MOMENTUM_VALIDATION_WORKER
            or settings.BOT_MODE != "PAPER"
            or settings.POSTFILL_PAPER_ENABLED
        ):
            raise ValueError("DEDICATED_VALIDATION_WORKER_REQUIRED")
        native = settings.MOMENTUM_VALIDATION_ACCOUNT_ID
    if not native:
        raise ValueError("UNIQUE_STREAM_ACCOUNT_REQUIRED")
    paper.configured()

    class PaperStream(TradingStream):
        async def _start_ws(self):
            updates.changed(False)
            await paper.identity(native)
            await super()._start_ws()
            async with asyncio.timeout(5):
                ack = json.loads(await self._ws.recv())
            if ack.get("stream") != "listening" or ack.get("data", {}).get("streams") != [
                "trade_updates"
            ]:
                raise ValueError("TRADE_UPDATES_SUBSCRIPTION_NOT_CONFIRMED")
            updates.changed(True, native)

        async def close(self):
            updates.changed(False)
            await super().close()

    stream = PaperStream(
        settings.ALPACA_KEY_ID, settings.ALPACA_SECRET_KEY, paper=True, raw_data=True
    )

    async def event(_):
        if updates.connected and updates.native == native:
            updates.changed(True, native)

    stream.subscribe_trade_updates(event)
    try:
        await stream._run_forever()
    finally:
        updates.changed(False)
