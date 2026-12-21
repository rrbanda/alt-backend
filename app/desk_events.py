"""Facts-only session events for the #desk feed (alt-agi spec 0001, K2).

The worker posts one JSON envelope per event to ``ALTOGUARDA_DESK_EVENTS_URL`` (empty =
disabled); alt-infra's bridge renders them in Mattermost. Schema:
``contracts/desk-events.schema.json`` (shipped in the image at
/app/contracts/desk-events.schema.json).

Events (``type``): session.start, session.go_nogo, entry.filled, exit.filled,
session.halt, session.eod. They report what happened, never advice. A halt also goes
through the alert path (app.alerting), which pages; this feed is not a paging channel.

``emit()`` never waits for the network and never raises: a slow or dead feed cannot delay
an order, a close or a flatten. Delivery is best effort with no retries (the database is
the record; this is a narration of it). Events carry no account number or credentials.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

SCHEMA = "altoguarda.desk-event.v1"
EVENT_TYPES = ("session.start", "session.go_nogo", "entry.filled", "exit.filled",
               "session.halt", "session.eod")
TIMEOUT_SECONDS = 3.0
_background: set[asyncio.Task[bool]] = set()


def _url() -> str:
    return str(getattr(settings, "ALTOGUARDA_DESK_EVENTS_URL", "") or "").strip()


def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_plain(v) for v in value]
    return value


def envelope(event_type: str, session_date: date | str | None,
             data: dict[str, Any]) -> dict[str, Any]:
    if event_type not in EVENT_TYPES:
        raise ValueError(f"unknown desk event type {event_type!r}")
    return {
        "schema": SCHEMA,
        "type": event_type,
        "ts": datetime.now(UTC).isoformat(),
        "strategy": "ALT-ORB-01",
        "environment": str(getattr(settings, "ENVIRONMENT", "paper")),
        "installation_id": str(getattr(settings, "INSTALLATION_ID", "") or ""),
        "session_date": _plain(session_date),
        "data": _plain(data),
    }


async def post(event_type: str, session_date: date | str | None, data: dict[str, Any]) -> bool:
    """Deliver one event. True if delivered; False if disabled or failed (logged)."""
    url = _url()
    if not url:
        return False
    try:
        body = envelope(event_type, session_date, data)
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS, follow_redirects=False) as c:
            (await c.post(url, json=body)).raise_for_status()
        return True
    except Exception as exc:  # noqa: BLE001 — narration only; must never affect trading
        logger.warning("desk_event_failed type=%s err=%r", event_type, exc)
        return False


def emit(event_type: str, session_date: date | str | None = None, **data: Any) -> None:
    """Send an event without waiting (use from trading code). No-op outside an event loop
    or when the feed is not configured."""
    if not _url():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    try:
        task: asyncio.Task[bool] = asyncio.Task(
            post(event_type, session_date, data), loop=loop, eager_start=True)
    except Exception:  # noqa: BLE001 — never let narration raise into the caller
        logger.warning("desk_event_schedule_failed type=%s", event_type, exc_info=True)
        return
    if not task.done():
        _background.add(task)
        task.add_done_callback(_background.discard)
