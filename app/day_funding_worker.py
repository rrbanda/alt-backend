"""AR-002/004. Turn committed rules-only signals into owner-review tickets."""

import asyncio
from datetime import UTC, datetime
import json
import logging
from pathlib import Path

import httpx
from fastapi import HTTPException
from cryptography.exceptions import InvalidSignature
from sqlalchemy import select, update

from app.auth import User
from app.config import settings
from app.database import async_session_factory
from app.models.day_review import FundingDelivery
from app.models.account import Account
from app.services.paper_balance import DAY_POLICY
from app.models.strategy import StrategyActivation
from app.models.strategy_agent import AgentRun
from app.services import day_account_source as source, day_review
from app.services.activations import grant_state
from app.services.strategy_agent import run_query
from app.research.day_breakout import VERSION


async def request_record(path, request):
    if not Path(path).is_absolute():
        raise ValueError("INVALID_SOURCE_SOCKET")
    async with httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(uds=path), trust_env=False, follow_redirects=False
    ) as client:
        async with client.stream("POST", "http://accounting/funding", json=request) as response:
            response.raise_for_status()
            raw = bytearray()
            async for chunk in response.aiter_bytes():
                raw.extend(chunk)
                if len(raw) > 1048576:
                    raise ValueError("SOURCE_DELIVERY_TOO_LARGE")
    return json.loads(raw)


async def one(*, sessions=async_session_factory, request=request_record, observe=source.observe):
    if settings.TRADING_MODE != "PAPER" or settings.ENVIRONMENT not in {"test", "paper"}:
        raise ValueError("PAPER_DEPLOYMENT_REQUIRED")
    scope = settings.gate_scope
    async with sessions.begin() as db:
        now = datetime.now(UTC)
        await db.execute(
            update(FundingDelivery)
            .where(
                FundingDelivery.scope == scope,
                FundingDelivery.state.in_(["QUEUED", "CLAIMED"]),
                FundingDelivery.deadline <= now,
            )
            .values(state="EXPIRED", finished=now, reason="ORIGINAL_WINDOW_ENDED")
        )
        j = await db.scalar(
            select(FundingDelivery)
            .where(
                FundingDelivery.scope == scope,
                FundingDelivery.state == "QUEUED",
                FundingDelivery.deadline > now,
            )
            .order_by(FundingDelivery.deadline, FundingDelivery.run_id, FundingDelivery.sid)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if not j:
            return False
        r = await db.get(AgentRun, j.run_id)
        a = await db.get(StrategyActivation, r.activation)
        h = (r.baseline.get("rulesHandoffs", {}).get(j.sid) or {}).get("terms")
        en = source.ENROLLED.get((scope, a.account_id))
        native = (a.requested_limits or {}).get("fundingBasis") == DAY_POLICY
        acct = await db.get(Account, a.account_id)
        if (
            not h
            or r.scope != scope
            or r.baseline.get("selectionVersion") != VERSION
            or a.version != VERSION
            or a.scope != scope
            or a.actor != settings.OWNER_SUBJECT
            or a.revision != r.revision
            or a.mode != "PAPER"
            or not a.active
            or grant_state(a, now) != "QUALIFICATION_REQUIRED"
            or not acct
            or acct.scope != scope
            or not acct.broker_account_ref
            or acct.disconnected_at
            or (
                not native
                and (
                    not en
                    or not en.socket_path
                    or en.expires <= now
                    or en.broker_account != acct.broker_account_ref
                )
            )
            or (await db.scalar(run_query(a).limit(1))).id != r.id
        ):
            j.state, j.reason, j.finished = "BLOCKED", "DAY_SOURCE_OR_ACTIVATION_UNAVAILABLE", now
            return True
        req = dict(
            scope=scope,
            deskAccount=a.account_id,
            nativeAccount=acct.broker_account_ref,
            assetId=h["instrumentId"],
            signalId=j.sid,
            runId=r.id,
            termsDigest=h["termsDigest"],
            entryExpiresAt=h["entryExpiresAt"],
        )
        j.started, j.state = now, "CLAIMED"
        automatic = a.requested_limits.get("entryApproval") == "DAY_SESSION_AUTO_V1"
        key = (r.id, j.sid)
        desk, deadline, user = a.account_id, j.deadline, User(a.actor, None, scope)
    try:
        async with asyncio.timeout(max(0, (deadline - datetime.now(UTC)).total_seconds())):
            async with asyncio.TaskGroup() as group:
                delivery = None if native else group.create_task(request(en.socket_path, req))
                sample = group.create_task(observe(req["nativeAccount"]))
            async with sessions.begin() as db:
                from app.services import ticket_service as ts

                # Same lock order as the owner-review API: gate before activation.
                if await ts.locked_gate(db, scope) != "OPEN":
                    ts.deny("TRADING_GATE_CLOSED")
                job = await db.get(FundingDelivery, key, with_for_update=True)
                if job.state != "CLAIMED":
                    return True
                await source.stage(
                    db, user, desk, *key, delivery.result() if delivery else None, sample.result()
                )
                ticket = await day_review.prepare(db, user, desk, key[1], scheduled=True)
                if automatic:
                    from app.schemas.tickets import RevisionIn
                    from app.services import postfill_engine

                    tid = ticket["ticketId"]
                    await ts.claim(
                        db,
                        tid,
                        scope,
                        user.id,
                        f"scheduled:{tid}",
                        RevisionIn(expectedRevision=ticket["revision"]),
                        bounded_grant=True,
                    )
                    t = await ts.get_ticket(db, tid, scope)
                    legs = await ts.get_ticket_legs(db, tid, scope)
                    await postfill_engine.stage(db, t, legs[0], user)
                done = datetime.now(UTC)
                if done >= min(deadline, datetime.fromisoformat(ticket["expiresAt"])):
                    raise TimeoutError()
                job.state, job.ticket_id, job.finished = (
                    ("AUTHORIZED" if automatic else "READY"),
                    ticket["ticketId"],
                    done,
                )
    except (
        ValueError,
        TypeError,
        KeyError,
        ArithmeticError,
        HTTPException,
        InvalidSignature,
        ExceptionGroup,
        TimeoutError,
    ) as e:
        async with sessions.begin() as db:
            j = await db.get(FundingDelivery, key, with_for_update=True)
            if j.state == "CLAIMED":
                j.finished = datetime.now(UTC)
                expired = j.finished >= deadline or isinstance(e, TimeoutError)
                j.state = "EXPIRED" if expired else "BLOCKED"
                j.reason = (
                    "ORIGINAL_WINDOW_ENDED"
                    if expired
                    else (
                        e.detail["error"][:96]
                        if isinstance(e, HTTPException)
                        and isinstance(e.detail, dict)
                        and "error" in e.detail
                        else "ACCOUNT_DELIVERY_FAILED"
                        if isinstance(e, ExceptionGroup)
                        else "ACCOUNT_EVIDENCE_REJECTED"
                    )
                )
    return True


async def run():
    while True:
        try:
            if await one():
                continue
        except Exception as e:
            logging.error("DAY funding worker: %s", type(e).__name__)
        await asyncio.sleep(0.2)
