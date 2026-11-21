"""One fresh worker process for the disconnected deployed-image replay only."""
import asyncio
import json
import sys
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from app import momentum_worker as worker
from app.brokers import momentum_updates
from app.database import async_session_factory, engine
from app.models.momentum_worker import MomentumRunPosition as Position
from app.services import standing_grant, validation_book


async def step(data):
    if not engine.url.database.startswith("alt_test_") or engine.url.host != "127.0.0.1":
        raise ValueError("DISPOSABLE_REPLAY_ONLY")
    now = datetime.fromisoformat(data["now"])
    async with async_session_factory() as db:
        stored = await db.get(Position, data["position"])
        plan = stored.terms["plan"]
        if data.get("statement"):
            from app.services import momentum_pnl
            assert stored.state=="CLOSED"
            key=(stored.scope,stored.account_id,plan["account"],stored.id,
                 worker.digest(stored.observation["executions"]))
            momentum_pnl.FINAL_FEES[key]=momentum_pnl.FinalFees("simulated-statement",Decimal(".03"))
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)
    standing_grant.datetime = Clock
    momentum_updates.updates.changed(True, plan["account"])
    book = data["book"]
    async def sample(p, claims, at):
        assert at == now
        return dict(**book, sessionClose=worker.m.schedule(now.date(),now.date())[now.date()],
                    bid=Decimal(p["limit"])-Decimal(".01"),ask=Decimal(p["limit"]),
                    earningsDue=False,isOpen=True,clockAt=now,quoteUntil=now+timedelta(seconds=5))
    async def account_sample(native):
        assert native == plan["account"]
        return {"at":now,**data["accountBook"]}
    validation_book.account_sample=account_sample
    sent=[]
    async def send(p,cmd,prewrite):
        assert data["entry"] and cmd["kind"]=="ENTRY"
        await prewrite()
        sent.append(cmd["id"])
    await worker.cycle(data["position"],transport=SimpleNamespace(sample=sample,send=send),
                       clock=lambda:now)
    async with async_session_factory() as db:
        row=await db.get(Position,data["position"])
        print(json.dumps(dict(sent=sent,state=row.state,observation=row.observation)))


if __name__=="__main__":
    asyncio.run(step(json.load(sys.stdin)))
