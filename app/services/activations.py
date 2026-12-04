"""AR-001/007. One selected strategy per owner, mode and account."""

from datetime import UTC, datetime, timedelta
from functools import lru_cache
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.auth import User
from app.config import settings
from app.models.account import Account
from app.models.activity import ActivityEvent
from app.models.strategy import ActivationRun, DeskScan, StrategyActivation
from app.services import session_scan as scanner
from app.services import strategy_catalog as catalog
from app.services.audit import append_audit_event


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    strategyVersion: str
    enabled: bool
    expectedRevision: int = Field(ge=0)
    requestedLimits: None = None


def scope(user):
    return select(StrategyActivation).where(
        StrategyActivation.scope == user.scope,
        StrategyActivation.actor == user.id,
        StrategyActivation.mode == settings.TRADING_MODE.value,
    )


def utcnow():
    return datetime.now(UTC)


def view(a):
    return dict(
        activationId=a.id,
        accountId=a.account_id,
        strategyVersion=a.version,
        revision=a.revision,
        enabled=a.active,
        mode=a.mode,
        executionAuthority="NONE",
        requestedLimits=a.requested_limits,
        canonicalGrant=None,
        executionStatus="SCAN_ONLY",
        schedule="NYSE_SESSION_CLOSE",
        nextCheckAt=a.next_check.isoformat() if a.active else None,
    )


async def change(db, user, account_id, cmd):
    if settings.TRADING_MODE != "PAPER" or settings.ENVIRONMENT not in {"paper", "test"}:
        raise HTTPException(403, {"error": "PAPER_DEPLOYMENT_REQUIRED"})
    if cmd.strategyVersion not in catalog.registry():
        raise HTTPException(404, {"error": "STRATEGY_NOT_FOUND"})
    limits = None
    account = await db.scalar(
        select(Account)
        .where(Account.id == account_id, Account.scope == user.scope)
        .with_for_update()
    )
    if not account:
        raise HTTPException(404, {"error": "ACCOUNT_NOT_FOUND"})
    if cmd.enabled and (account.disconnected_at or account.type != "TAXABLE"):
        raise HTTPException(409, {"error": "ACTIVE_TAXABLE_ACCOUNT_REQUIRED"})
    a = await db.scalar(
        scope(user).where(StrategyActivation.account_id == account_id).with_for_update()
    )
    if (a.revision if a else 0) != cmd.expectedRevision:
        raise HTTPException(409, {"error": "ACTIVATION_REVISION_CONFLICT"})
    if not a:
        if not cmd.enabled:
            raise HTTPException(409, {"error": "NO_ACTIVE_STRATEGY"})
        a = StrategyActivation(
            id=str(uuid4()),
            scope=user.scope,
            actor=user.id,
            mode="PAPER",
            account_id=account_id,
            revision=0,
        )
        db.add(a)
    elif (
        a.version == cmd.strategyVersion
        and a.active == cmd.enabled
        and a.requested_limits == limits
    ):
        return view(a)
    elif not cmd.enabled and a.version != cmd.strategyVersion:
        raise HTTPException(409, {"error": "ACTIVATION_VERSION_CONFLICT"})
    a.active = cmd.enabled
    a.version = cmd.strategyVersion
    a.requested_limits = limits
    a.signed_grant = None
    a.revision += 1
    a.next_check = utcnow()
    await append_audit_event(
        db,
        scope=user.scope,
        actor=user.id,
        event_type="STRATEGY_ACTIVATION_CHANGED",
        causal_refs=[a.id, account_id],
    )
    return view(a)


@lru_cache(maxsize=16)
def schedule(local_date, version):
    import pandas_market_calendars as calendars

    cal = calendars.get_calendar("NYSE").schedule(
        start_date=local_date - timedelta(days=16), end_date=local_date + timedelta(days=16)
    )
    return [
        (d.date(), close.to_pydatetime() + timedelta(minutes=15))
        for d, close in cal.market_close.items()
    ]


def slot(now, version):
    calendar = schedule(now.astimezone(scanner.ET).date(), version)
    return max(d for d, t in calendar if t <= now), min(t for _, t in calendar if t > now)


def runs(a):
    return select(ActivationRun).where(
        ActivationRun.activation_id == a.id, ActivationRun.revision == a.revision
    )


def history(a):
    return select(ActivationRun).where(
        ActivationRun.activation_id == a.id, ActivationRun.version == a.version
    )


async def process_one(db, now, *, only_version=None):
    _registry = catalog.registry()
    a = await db.scalar(
        select(StrategyActivation)
        .where(
            StrategyActivation.scope == settings.gate_scope,
            StrategyActivation.actor == settings.OWNER_SUBJECT,
            StrategyActivation.mode == "PAPER",
            StrategyActivation.active.is_(True),
            StrategyActivation.next_check <= now,
            StrategyActivation.version.in_(list(_registry)),
            *([StrategyActivation.version == only_version] if only_version else []),
        )
        .order_by(StrategyActivation.next_check, StrategyActivation.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if not a:
        return False
    if settings.TRADING_MODE != "PAPER" or settings.ENVIRONMENT not in {"paper", "test"}:
        raise RuntimeError("Paper deployment required")
    day, next_due = slot(now, a.version)
    attempt = await db.scalar(runs(a).where(ActivationRun.session == day))
    if attempt and attempt.scan_id:
        a.next_check = next_due
        return True
    if not attempt:
        attempt = ActivationRun(
            id=str(uuid4()),
            activation_id=a.id,
            version=a.version,
            revision=a.revision,
            session=day,
            observed=now,
            result={},
        )
        db.add(attempt)
    attempt.observed = now
    account = await db.get(Account, a.account_id)
    user = User(a.actor, None, a.scope)
    previous = await db.scalar(
        runs(a)
        .where(ActivationRun.scan_id.is_not(None))
        .order_by(ActivationRun.session.desc())
        .limit(1)
    )
    try:
        if (
            not account
            or account.scope != a.scope
            or account.disconnected_at
            or account.type != "TAXABLE"
        ):
            a.active = False
            raise HTTPException(409, {"error": "ACCOUNT_UNAVAILABLE"})
        scan_fn = _registry[a.version]
        result = await scan_fn(
            db, user, scanner.ScanRequest(strategyVersion=a.version, session=day)
        )
        await db.flush()
        batch = await db.get(DeskScan, result["scanId"])
        prior = await db.get(DeskScan, previous.scan_id) if previous else None
        old = {s["instrumentId"]: s for s in prior.selections} if prior else {}
        new = {s["instrumentId"]: s for s in batch.selections}
        attempt.scan_id = batch.id
        await db.flush()
        decisions = []
        for s in new.values():
            refs = batch.evidence[s["signalId"]]["citations"]
            # Filing accession URL or PEAD issuer/release key, independent of scan ID and archive hash.  # noqa: E501
            event_ref = refs[0]
            from app.research.decisions import digest

            event_key = digest(
                [a.scope, a.actor, a.mode, a.account_id, a.version, s["instrumentId"], event_ref]
            )
            from app.brokers.alpaca_order_terms import profile_vetoes
            from app.services.strategy_execution_policy import placement_blocks

            # Scan results contain market evidence only. No matched quote is a
            # funding snapshot, and the simple-order probe cannot execute this grant.
            authority = "SCAN_ONLY"
            blocks = placement_blocks(
                strategy_qualified=s["eligibility"] == "ACTIONABLE",
                grant_valid=authority == "QUALIFICATION_REQUIRED",
                account_verified=False,
                broker_vetoes=(
                    ["POST_FILL_PAPER_CONFORMANCE_REQUIRED", "TIMED_EXIT_UNQUALIFIED"]
                    if (a.requested_limits or {}).get("protectionPolicy") == "POST_FILL_GTC_V1"
                    else profile_vetoes()
                ),
            )
            decisions.append(
                dict(
                    eventKey=event_key,
                    signalId=s["signalId"],
                    symbol=s["symbol"],
                    state="BLOCKED",
                    reasonCodes=list(dict.fromkeys([*s["reasonCodes"], authority, *blocks])),
                    brokerOrderId=None,
                )
            )
        attempt.result = dict(
            status="COMPLETE",
            coverage=result["coverage"],
            matched=len(new),
            added=sorted(new.keys() - old.keys()),
            persisted=sorted(new.keys() & old.keys()),
            removed=sorted(old.keys() - new.keys()) if result["coverage"] == "COMPLETE" else [],
            reasons=result["reasonCodes"],
            executionStatus="SCAN_ONLY",
            orderDecisions=decisions,
        )
        a.next_check = next_due
    except HTTPException as e:
        attempt.result = dict(
            status="FAILED",
            coverage="UNAVAILABLE",
            matched=None,
            added=[],
            persisted=[],
            removed=[],
            reasons=[e.detail["error"]],
            executionStatus="DATA_UNAVAILABLE",
            orderDecisions=[],
        )
        a.next_check = min(now + timedelta(minutes=5), next_due)
    if attempt.scan_id or not await db.scalar(
        select(ActivityEvent.id).where(
            ActivityEvent.scope == a.scope, ActivityEvent.reference_id == attempt.id
        )
    ):
        db.add(
            ActivityEvent(
                id=str(uuid4()),
                scope=a.scope,
                account_id=a.account_id,
                event_type="SCHEDULED_SCAN",
                reference_id=attempt.id,
                description=f"{a.version} {day}: {attempt.result['status']}",
            )
        )
    return True


async def selected(db, user, account_id):
    return await db.scalar(scope(user).where(StrategyActivation.account_id == account_id))


async def watchlist(db, a, cursor):
    q = (history(a) if not a.active else runs(a)).order_by(
        ActivationRun.session.desc(), ActivationRun.revision.desc()
    )
    latest = await db.scalar(q.limit(1))
    usable = await db.scalar(q.where(ActivationRun.scan_id.is_not(None)).limit(1))
    if not latest:
        raise HTTPException(503, {"error": "FIRST_SCHEDULED_SCAN_PENDING"})
    batch = await db.get(DeskScan, usable.scan_id) if usable else None
    from app.services.strategy_output import page

    response = await page(
        db,
        account_id=a.account_id,
        mode=a.mode,
        version=a.version,
        batch=batch,
        cursor=cursor,
        attempt=latest,
        active=a.active,
    )
    if usable:
        decisions = {
            d["signalId"]: d for d in usable.result.get("orderDecisions", []) if d.get("ticketId")
        }
        for item in response["items"]:
            if d := decisions.get(item["signalId"]):
                item["ticketId"] = d["ticketId"]
    return response
