"""Read-only service API for the exact configured Paper desk."""

import os
from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.brokers import alpaca_paper as p
from app.database import get_db
from app.models.account import Account
from app.services.paper_credentials import service
from app.services.validation_book import account_sample

router = APIRouter(prefix="/paper-service", tags=["Trading"])


@router.get("/{view}", operation_id="readPaperServiceView")
async def report(
    view: Literal["status", "positions", "orders", "fills", "performance", "reconciliation"],
    key: str | None = Header(None, alias="X-API-Key"),
    db: AsyncSession = Depends(get_db),
):
    try:
        r = service(key, view, datetime.now(UTC))
    except (OSError, KeyError, ValueError, TypeError):
        raise HTTPException(403, {"error": "PAPER_SERVICE_KEY_DENIED"}) from None
    a = (
        await db.scalars(
            select(Account).where(
                Account.scope == r["scope"],
                Account.broker_account_ref == r["native"],
                Account.disconnected_at.is_(None),
            )
        )
    ).one_or_none()
    if not a:
        raise HTTPException(409, {"error": "ACCOUNT_BINDING_CHANGED"})
    p.assert_binding(a)
    base = dict(account=a.id, brokerAccountSuffix=r["native"][-4:], mode="PAPER", view=view)
    if view == "status":
        row = (
            (
                await db.execute(
                    text("""select g.gate_status,e.generation from trading_gates g
                join paper_validation_epochs e on e.scope=g.environment||':'||g.installation_id
                where e.scope=:s"""),
                    dict(s=r["scope"]),
                )
            )
            .mappings()
            .one_or_none()
        )
        return base | dict(gate=dict(row) if row else None, observedAt=datetime.now(UTC))
    if view == "performance":
        # Mechanical experiments and external positions never contribute strategy performance.
        rows = (
            await db.execute(
                text("""select id,state,observation,terms from momentum_run_positions
                where scope=:s and account_id=:d and terms->'plan'->>'groupMode'=
                'ALT_MOM_STANDING_RANKED_BRACKET_V1' order by id"""),
                dict(s=r["scope"], d=a.id),
            )
        ).mappings()
        return base | dict(
            basis="ATTRIBUTED_SWING_RECEIPTS",
            positions=[
                dict(
                    id=x["id"],
                    state=x["state"],
                    realizedGrossUsd=(x["observation"] or {}).get("realizedGrossUsd"),
                    estimatedCostAdjustedUsd=(
                        str(
                            Decimal(x["observation"]["realizedGrossUsd"])
                            - Decimal(x["terms"]["plan"]["feeBoundUsd"])
                        )
                        if x["state"] == "CLOSED"
                        and (x["observation"] or {}).get("realizedGrossUsd") is not None
                        and x["terms"]["plan"].get("feeBoundUsd") is not None
                        else None
                    ),
                    realizedNetUsd=(x["observation"] or {}).get("realizedNetUsd"),
                    feeEvidenceRef=(x["observation"] or {}).get("feeEvidenceRef"),
                )
                for x in rows
            ],
        )
    if os.getenv("PORTABLE_PAPER_READ_PROJECTIONS") == "1":
        # Existing authorization, desk binding and output shape are unchanged.
        # The private reader validates the exact native binding independently.
        from ops.portable.read_boundary import request

        result = await request("api", dict(op=view, account=r["native"]))
        return base | dict(basis="BROKER_ACCOUNT", **result)
    snap = await account_sample(r["native"])
    payload = {
        "positions": snap["positions"],
        "orders": snap["orders"],
        "fills": [x for x in snap["activities"] if x["activity_type"] == "FILL"],
        "reconciliation": {
            k: snap[k] for k in ("reconciled", "accountEquity", "bookedCash", "openOrderIds")
        },
    }
    return base | dict(basis="BROKER_ACCOUNT", observedAt=snap["at"], data=payload[view])
