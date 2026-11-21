"""Transport adapter for the deployed Hermes harness. Backend sends a qualitative packet."""

import asyncio
import json
from urllib.parse import urlsplit

import httpx

from app.config import settings


async def explain(packet, *, report_errors=False):
    base = settings.HERMES_API_URL.rstrip("/")
    if not base or not settings.HERMES_MODEL:
        return None
    url = urlsplit(base)
    if (
        url.username
        or url.password
        or url.query
        or url.fragment
        or not url.hostname
        or (
            url.scheme != "https"
            and not (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"})
        )
    ):
        return None
    headers = (
        {"Authorization": "Bearer " + settings.HERMES_API_KEY} if settings.HERMES_API_KEY else {}
    )
    try:
        async with asyncio.timeout(settings.HERMES_TIMEOUT_SECONDS):
            async with httpx.AsyncClient(
                trust_env=False, follow_redirects=False, timeout=settings.HERMES_TIMEOUT_SECONDS
            ) as client:
                r = await client.post(
                    base + "/chat/completions",
                    headers=headers,
                    json={
                        "model": settings.HERMES_MODEL,
                        "stream": False,
                        "max_tokens": 384,
                        "messages": [
                            {"role": "user", "content": json.dumps(packet, sort_keys=True)}
                        ],
                    },
                )
                r.raise_for_status()
                content = r.json()["choices"][0]["message"]["content"]
                return (
                    content
                    if isinstance(content, str) and 0 < len(content.strip()) <= 6000
                    else None
                )
    except (TimeoutError, httpx.TimeoutException):
        if report_errors:
            raise TimeoutError("HERMES_TIMEOUT") from None
        return None
    except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError):
        return None
