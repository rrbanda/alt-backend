# ADR-002: Wall-Clock 60-Second Polling Chunks Instead of asyncio.sleep

**Status:** Accepted  
**Date:** 2026-11-28  
**Context:** OR collection timing, entry cutoff, EOD liquidation scheduling

## Decision

Implement all timed waits as 60-second polling loops that check `datetime.now(UTC)` against a target, rather than a single `asyncio.sleep(total_seconds)` call.

```python
async def _wait_until(target: datetime) -> None:
    while True:
        remaining = (target - datetime.now(UTC)).total_seconds()
        if remaining <= 0:
            return
        await asyncio.sleep(min(60.0, remaining))
```

## Context

`asyncio.sleep()` uses `CLOCK_MONOTONIC` internally. On macOS (the development host), `CLOCK_MONOTONIC` pauses when the machine enters sleep/suspend mode. A developer machine sleeping at 11 PM would cause:

- `asyncio.sleep(40532)` (time until 9:30 AM ET) to freeze
- The timer would resume counting from where it left off
- OR collection would begin hours late; EOD liquidation would fire at the wrong time
- Positions could remain open overnight on a paper account

This was confirmed in production when the OR window was missed after the host machine slept.

## Consequences

**Positive:**
- Wall-clock correctness: `datetime.now(UTC)` always reads real-time, unaffected by host sleep
- Accurate EOD liquidation, OR collection, and entry cutoff timing
- Safe on any host (Linux containers, Mac dev, Kubernetes)

**Negative:**
- Slightly higher CPU use: wakes up once per minute instead of zero times
- Longer max jitter: up to 60 seconds late instead of instant (acceptable for OR timing; EOD fires 15 min before close)
- Two functions (`_wait_until`, `_sleep_until`) with identical bodies — consolidated to one implementation with an alias

## References

- Mac host sleep timer freeze: Python bug with CLOCK_MONOTONIC
- Fix commit: 7786299 (`_wait_until uses wall-clock chunks to survive Mac host sleep`)
