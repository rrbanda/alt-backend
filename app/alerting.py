"""Best-effort critical alerts to a webhook (Slack-compatible JSON).

Prometheus + Alertmanager (rrbanda/alt-infra, kube/k8s/components/monitoring/) is the
primary alerting path on Kubernetes.
This covers deployments without it (a single VM running podman) and the events that
must reach a human even if metrics are not scraped: a crashed session, a lost
single-instance lock, a stuck reconciliation loop.

Configured by ``ALTOGUARDA_ALERT_WEBHOOK_URL`` (empty = disabled). Never raises.
Trading code calls ``fire()``, which never waits for the network: a slow or
black-holed webhook cannot delay a close or a flatten. Identical events are
rate-limited (after a successful delivery) so a flapping condition cannot flood
the channel, and a failed delivery is retried by the next occurrence.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

ALERT_TIMEOUT_SECONDS = 5.0
ALERT_MIN_INTERVAL_SECONDS = 900  # same event key at most once per 15 min
_last_sent: dict[str, float] = {}
_in_flight: set[str] = set()
_background: set[asyncio.Task[bool]] = set()


def _webhook_url() -> str:
    return str(getattr(settings, "ALTOGUARDA_ALERT_WEBHOOK_URL", "") or "").strip()


def _auth_headers(url: str) -> dict[str, str]:
    """Bearer the worker's alt-agi token ONLY when the webhook is alt-agi itself (same
    scheme/host/port as ALT_AGI_API_URL) — never leak the token to a third-party webhook."""
    from urllib.parse import urlsplit
    token = str(getattr(settings, "ALT_AGI_API_TOKEN", "") or "").strip()
    agi = str(getattr(settings, "ALT_AGI_API_URL", "") or "").strip()
    if not token or not agi:
        return {}
    a, w = urlsplit(agi), urlsplit(url)
    same = (a.scheme, a.hostname, a.port) == (w.scheme, w.hostname, w.port)
    return {"Authorization": f"Bearer {token}"} if same else {}


async def notify(event: str, message: str, severity: str = "critical", **fields: Any) -> bool:
    """Post one alert. Returns True if delivered, False if disabled, throttled or failed."""
    url = _webhook_url()
    if not url:
        return False
    # Per symbol: one symbol's alert must not suppress another's.
    key = f"{event}:{severity}:{fields.get('symbol', '')}"
    now = time.monotonic()
    if now - _last_sent.get(key, -1e9) < ALERT_MIN_INTERVAL_SECONDS or key in _in_flight:
        return False
    _in_flight.add(key)
    env = getattr(settings, "ENVIRONMENT", "paper")
    detail = " ".join(f"{k}={v}" for k, v in sorted(fields.items()))
    text = f"[{severity.upper()}] altoguarda/{env} {event}: {message}"
    if detail:
        text += f" ({detail})"
    payload = {"text": text, "event": event, "severity": severity, "environment": env,
               **{k: str(v) for k, v in fields.items()}}
    try:
        async with httpx.AsyncClient(timeout=ALERT_TIMEOUT_SECONDS, follow_redirects=False) as c:
            headers = _auth_headers(url)
            r = await (c.post(url, json=payload, headers=headers) if headers
                       else c.post(url, json=payload))
            r.raise_for_status()
        _last_sent[key] = time.monotonic()  # throttle only what was delivered
        return True
    except Exception as exc:  # noqa: BLE001 — alerting must never take trading down; logged
        logger.warning("alert_delivery_failed event=%s err=%r", event, exc)
        return False
    finally:
        _in_flight.discard(key)


def fire(event: str, message: str, severity: str = "critical", **fields: Any) -> None:
    """Send an alert without waiting for the network (use from trading code).

    Runs ``notify`` as an eager task: it executes synchronously up to its first network
    await, then returns control to the caller; delivery finishes in the background. A
    reference is kept until it completes so the task is not garbage-collected. Outside
    an event loop this is a no-op.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task: asyncio.Task[bool] = asyncio.Task(
        notify(event, message, severity, **fields), loop=loop, eager_start=True
    )
    if not task.done():
        _background.add(task)
        task.add_done_callback(_background.discard)
