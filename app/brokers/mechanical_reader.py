"""Fixed Paper GET surface for the quarantined trial's reconciliation receipts."""

import json
import re
from decimal import Decimal
from uuid import UUID

import httpx

from app.brokers import alpaca_paper as p
from app.config import settings


class ReceiptReader:
    def __init__(self):
        p.configured()
        self.client = httpx.AsyncClient(
            base_url=p.PAPER + "/v2/",
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(
                settings.ALPACA_READ_TIMEOUT_SECONDS,
                connect=settings.ALPACA_CONNECT_TIMEOUT_SECONDS,
            ),
            headers={
                "APCA-API-KEY-ID": settings.ALPACA_KEY_ID,
                "APCA-API-SECRET-KEY": settings.ALPACA_SECRET_KEY,
            },
        )

    async def close(self):
        await self.client.aclose()

    async def _get(self, path, params, shape, *, exact=False):
        # Keep the leading slash: otherwise HTTPX interprets "orders:" as a URI scheme.
        response = await self.client.get(path, params=params)
        if response.request.url.path != "/v2" + path:
            raise ValueError("PAPER_REQUEST_PATH_CHANGED")
        if response.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            raise ValueError("PAPER_RESPONSE_TYPE_UNKNOWN")

        def unique(pairs):
            value = dict(pairs)
            if len(value) != len(pairs):
                raise ValueError("AMBIGUOUS_PAPER_RESPONSE")
            return value

        body = json.loads(response.content, parse_float=Decimal, object_pairs_hook=unique)
        if (
            exact
            and response.status_code == 404
            and isinstance(body, dict)
            and type(body.get("code")) is int
            and body
            in (
                {"code": 40410000, "message": "order not found"},
                {"code": 40410000, "message": "order not found for " + params["client_order_id"]},
            )
        ):
            return None
        if response.status_code != 200 or not isinstance(body, shape):
            raise ValueError("PAPER_GET_UNVERIFIED")
        return body

    async def __call__(self, path, params=None, *, shape=dict):
        if path not in {
            "/account",
            "/account/configurations",
            "/account/activities",
            "/positions",
            "/orders",
            "/clock",
        }:
            raise ValueError("FIXED_PAPER_READ_REQUIRED")
        return await self._get(path, params or {}, shape)

    async def parent(self, client):
        if not re.fullmatch(r"(?:pv2?|vx|spy)-[0-9a-f]{40}", client):
            raise ValueError("IMMUTABLE_CLIENT_REQUIRED")
        return await self._parent(client)

    async def ranked_parent(self, client):
        if not re.fullmatch(r"mom-[0-9a-f]{40}", client):
            raise ValueError("RANKED_CLIENT_REQUIRED")
        return await self._parent(client)

    async def day_fills(self, day):
        from datetime import date

        if date.fromisoformat(day).isoformat() != day:
            raise ValueError("EXACT_ACTIVITY_DAY_REQUIRED")
        return await self._get("/account/activities/FILL", {"date": day, "page_size": 100}, list)

    async def _parent(self, client):
        row = await self._get(
            "/orders:by_client_order_id", dict(client_order_id=client), dict, exact=True
        )
        if row is None:
            return None
        oid = str(UUID(row["id"]))
        if row["client_order_id"] != client or row["id"] != oid:
            raise ValueError("EXACT_ORDER_MISMATCH")
        nested = await self._get("/orders/" + oid, dict(nested="true"), dict)
        if nested["id"] != oid or nested["client_order_id"] != client:
            raise ValueError("NESTED_PARENT_MISMATCH")
        return nested

    async def order(self, oid):
        if str(UUID(oid)) != oid:
            raise ValueError("EXACT_NATIVE_ID_REQUIRED")
        row = await self._get("/orders/" + oid, {}, dict)
        if row.get("id") != oid:
            raise ValueError("NATIVE_ORDER_MISMATCH")
        return row
