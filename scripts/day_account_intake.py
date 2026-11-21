"""One private accounting-source delivery. Never accepts a ticker or places orders."""

import argparse
import asyncio
import json
import os
import stat
from pathlib import Path
from app.auth import User
from app.config import settings
from app.database import async_session_factory
from app.services import day_account_source as source


async def intake(path):
    if (
        settings.ENVIRONMENT != "paper"
        or settings.TRADING_MODE != "PAPER"
        or settings.BOT_MODE != "DISABLED"
    ):
        raise ValueError("READ_ONLY_PAPER_PROFILE_REQUIRED")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("PRIVATE_SOURCE_FILE_REQUIRED")
        raw = f.read(1048577)
    if len(raw) > 1048576:
        raise ValueError("SOURCE_DELIVERY_TOO_LARGE")
    packet = json.loads(raw)
    v = packet["body"]
    desk = v["deskAccount"]
    en = source.ENROLLED.get((settings.gate_scope, desk))
    if not en:
        raise ValueError("ACCOUNTING_SOURCE_NOT_ENROLLED")
    obs = await source.observe(en.broker_account)
    user = User(settings.OWNER_SUBJECT, None, settings.gate_scope)
    async with async_session_factory.begin() as db:
        await source.stage(db, user, desk, v["runId"], v["signalId"], packet, obs)
    print("DAY_PREFLIGHT_STAGED")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("packet", type=Path)
    asyncio.run(intake(p.parse_args().packet))
