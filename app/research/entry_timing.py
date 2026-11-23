"""AR-001/002: execution timing overlay on unchanged prior-close signals."""

from datetime import timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
OPEN = "ALT_MOM_PAPER_RTH_0930_V1"
LEGACY = "ALT_MOM_PAPER_0945_V1"


def start(at, policy):
    profile = policy.get("entryTiming", LEGACY)
    if at.utcoffset() is None or profile not in (OPEN, LEGACY):
        raise ValueError("INVALID_ENTRY_TIMING")
    return at.astimezone(ET).replace(
        hour=9, minute=30 if profile == OPEN else 45, second=0, microsecond=0
    )


def due(at, policy):
    first = start(at, policy)
    return first <= at < first + timedelta(minutes=1)


def possible(at):
    return due(at, {}) or due(at, {"entryTiming": OPEN})


def fields(policy):
    if policy.get("entryTiming", LEGACY) not in (OPEN, LEGACY):
        raise ValueError("INVALID_ENTRY_TIMING")
    return {"entryTiming": OPEN} if policy.get("entryTiming") == OPEN else {}


def check_open(policy, now, clock_at, quote_at):
    if policy.get("entryTiming") == OPEN:
        first = start(now, policy)
        if not (
            due(now, policy)
            and first <= clock_at <= now
            and first <= quote_at <= now
            and now - clock_at <= timedelta(seconds=5)
            and now - quote_at < timedelta(seconds=10)
        ):
            raise ValueError("REGULAR_OPEN_EVIDENCE_REQUIRED")
