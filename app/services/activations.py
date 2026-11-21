"""AR-001/007. One selected strategy per owner, mode and account."""

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
from typing import Annotated, Literal
from uuid import uuid4

import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select

from app.auth import User
from app.config import settings
from app.models.account import Account
from app.models.activity import ActivityEvent
from app.models.strategy import ActivationRun, DeskScan, StrategyActivation
from app.services import session_scan as scanner
from app.services import strategy_agent
from app.services.audit import append_audit_event


class PaperLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")
    maxOrderUsd: Annotated[str, Field(pattern=r"^[1-9][0-9]{0,7}(\.[0-9]{1,2})?$")]
    maxTotalUsd: Annotated[str, Field(pattern=r"^[1-9][0-9]{0,7}(\.[0-9]{1,2})?$")]
    maxExposureUsd: Annotated[str, Field(pattern=r"^[1-9][0-9]{0,7}(\.[0-9]{1,2})?$")]
    maxOrders: int = Field(strict=True, ge=1, le=100)
    expiresAt: AwareDatetime
    protectionPolicy: Literal["POST_FILL_GTC_V1"] | None = None
    entryApproval: Literal["OWNER_REVIEW", "DAY_SESSION_AUTO_V1"] | None = None
    sessionDate: date | None = None
    fundingBasis: Literal["DAY_ALPACA_BALANCES_V1"] | None = None
    timedExitPolicy: Literal["CURRENT_GRANT_SESSION20_V1"] | None = None

    @model_validator(mode="after")
    def valid(self):
        auto = self.entryApproval == "DAY_SESSION_AUTO_V1"
        if auto != (self.sessionDate is not None) or (auto and not self.fundingBasis):
            raise ValueError(
                "Automatic DAY requires one exchange session and native paper balances"
            )
        if auto:
            windows = strategy_agent.day_breakout.windows(self.sessionDate)
            if not windows or not windows[-1][0] < self.expiresAt <= windows[-1][1]:
                raise ValueError("Session grant must expire in the specified exchange session")
        if self.fundingBasis and (not self.entryApproval or self.timedExitPolicy):
            raise ValueError("DAY broker balances require owner review")
        if self.entryApproval and self.protectionPolicy != "POST_FILL_GTC_V1":
            raise ValueError("Owner review requires post-fill protection")
        if self.timedExitPolicy and self.protectionPolicy != "POST_FILL_GTC_V1":
            raise ValueError("Timed exit requires explicit post-fill protection")
        if min(Decimal(self.maxTotalUsd), Decimal(self.maxExposureUsd)) < Decimal(self.maxOrderUsd):
            raise ValueError("Cumulative budget must cover the per-order limit")
        return self


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    strategyVersion: str
    enabled: bool
    expectedRevision: int = Field(ge=0)
    requestedLimits: PaperLimits | None = None


class GrantApproval(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int = Field(ge=1)
    signatureHex: str = Field(pattern=r"^[a-fA-F0-9]{128}$")


def manifest(a):
    if not a.active or not a.requested_limits:
        return None
    terms = dict(
        profile="BOUNDED_PAPER_V1",
        scope=a.scope,
        actor=a.actor,
        mode=a.mode,
        accountId=a.account_id,
        strategyVersion=a.version,
        revision=a.revision,
        activationId=a.id,
        limits=a.requested_limits,
        side="BUY",
        orderType="LIMIT",
        entryTif="DAY",
        stopTif="GTC",
        requireAttachedStop=True,
    )
    if a.requested_limits.get("protectionPolicy") == "POST_FILL_GTC_V1":
        terms.update(
            profile="BOUNDED_POST_FILL_V1",
            requireAttachedStop=False,
            protectionPolicy="POST_FILL_GTC_V1",
            coverageGap="UNPROTECTED_UNTIL_STOP_WORKING",
            authorizeStopsForConfirmedFills=True,
        )
        if a.version == strategy_agent.day_breakout.VERSION:
            terms.update(
                profile="BOUNDED_DAY_REVIEW_V1",
                entryPolicy="ORB_RANGE_STOP_15M_V1",
                entryAuthority="RESERVE_ONLY",
                exitAuthority="EXACT_SEPARATE_DAY_ENDORSEMENT",
            )
            if a.requested_limits.get("entryApproval") == "DAY_SESSION_AUTO_V1":
                terms.update(
                    profile="DAY_SESSION_AUTO_V1",
                    entryAuthority="AUTOMATIC_LIMIT_BUY",
                    exitAuthority="CANCEL_OWN_PARENT_CANCEL_OWN_STOPS_MARKET_DAY_REMAINDER",
                    ownership="ORIGINATING_LEG_CONFIRMED_FILLS_ONLY",
                    exitTarget="BASELINE_DECISION_PLUS_15_MINUTES",
                    onUnknown="LOOKUP_ONLY",
                    renewal="NONE",
                )
        if a.version == scanner.sec_yoy.BASIC_VERSION:
            from app.research.sec_basic_entry import POLICY

            terms.update(entryPolicy=POLICY)
        if a.requested_limits.get("timedExitPolicy") == "CURRENT_GRANT_SESSION20_V1":
            terms.update(
                profile="BOUNDED_POST_FILL_SESSION20_V1",
                timedExit=dict(
                    policy="CURRENT_GRANT_SESSION20_V1",
                    session=20,
                    entrySessionCountsAsOne=True,
                    orderType="MARKET",
                    side="SELL",
                    timeInForce="CLS",
                    regularSessionOnly=True,
                    scope="FILLS_OF_ORIGINATING_TICKET_IN_SAME_ACCOUNT_AND_ASSET",
                    cancelOnly="OBSERVED_WORKING_STRATEGY_STOPS_FOR_THOSE_FILLS",
                    maxUnits="RECONCILED_REMAINING_OWNED_WHOLE_SHARES",
                    authority="RECHECK_ORIGINAL_CURRENT_GRANT_BEFORE_EACH_WRITE",
                    cutoff="QUALIFIED_BROKER_CUTOFF_FOR_THIS_SESSION_OR_BLOCK",
                    coverageGap="UNPROTECTED_FROM_CANCELLATION_UNTIL_SALE",
                    onAuthorityLoss="FREEZE_ALERT_RECONCILE_REQUIRE_FRESH_SCOPED_APPROVAL",
                    onUnknownOrResidual="RECONCILE_NO_AUTOMATIC_REPLACEMENT_OR_NEXT_SESSION_SALE",
                ),
            )
    return rfc8785.dumps(terms).decode()


def grant_state(a, now):
    if not a.active or not a.requested_limits:
        return "SCAN_ONLY"
    if now >= PaperLimits.model_validate(a.requested_limits).expiresAt:
        return "GRANT_EXPIRED"
    if not a.signed_grant:
        return "SIGNATURE_REQUIRED"
    try:
        Ed25519PublicKey.from_public_bytes(
            bytes.fromhex(settings.STRATEGY_GRANT_PUBLIC_KEY)
        ).verify(bytes.fromhex(a.signed_grant["signature"]), manifest(a).encode())
    except (KeyError, TypeError, ValueError, InvalidSignature):
        return "GRANT_INVALID"
    return "QUALIFICATION_REQUIRED"


async def basic_enrollment(db, user, account_id):
    from app.services.sec_qualification import require
    from app.models.risk import RiskSnapshot

    try:
        await require(db, user.scope, scanner.sec_yoy.BASIC_VERSION)
    except HTTPException as e:
        if e.detail.get("error") == "STRATEGY_QUALIFICATION_REQUIRED":
            raise HTTPException(409, {"error": "BASIC_IEX_VALIDATION_REQUIRED"}) from None
        raise
    r = await db.scalar(
        select(RiskSnapshot)
        .where(RiskSnapshot.scope == user.scope, RiskSnapshot.funded_account_id == account_id)
        .order_by(RiskSnapshot.as_of_utc.desc(), RiskSnapshot.id.desc())
        .limit(1)
    )
    if (
        not r
        or not r.funding_evidence_ref
        or r.settled_cash_usd is None
        or r.settled_cash_usd <= 0
        or not (timedelta(0) <= datetime.now(UTC) - r.as_of_utc < timedelta(seconds=60))
    ):
        raise HTTPException(409, {"error": "VERIFIED_FUNDED_CAPACITY_REQUIRED"})


async def approve(db, user, account_id, body):
    a = await db.scalar(
        scope(user).where(StrategyActivation.account_id == account_id).with_for_update()
    )
    if not a or a.revision != body.revision or not manifest(a):
        raise HTTPException(409, {"error": "ACTIVATION_REVISION_CONFLICT"})
    if settings.ENVIRONMENT == "paper" and a.version == scanner.sec_yoy.BASIC_VERSION:
        await basic_enrollment(db, user, account_id)
    if settings.TRADING_MODE != "PAPER" or settings.ENVIRONMENT not in {"paper", "test"}:
        raise HTTPException(403, {"error": "PAPER_DEPLOYMENT_REQUIRED"})
    key = settings.STRATEGY_GRANT_PUBLIC_KEY
    if not key:
        raise HTTPException(503, {"error": "PAPER_GRANT_SIGNER_NOT_ENROLLED"})
    if datetime.now(UTC) >= PaperLimits.model_validate(a.requested_limits).expiresAt:
        raise HTTPException(409, {"error": "PAPER_GRANT_EXPIRED"})
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(key)).verify(
            bytes.fromhex(body.signatureHex), manifest(a).encode()
        )
    except (ValueError, InvalidSignature):
        raise HTTPException(403, {"error": "INVALID_PAPER_GRANT_SIGNATURE"}) from None
    a.signed_grant = {
        "signature": body.signatureHex,
        "digest": sha256(manifest(a).encode()).hexdigest(),
    }
    await append_audit_event(
        db,
        scope=user.scope,
        actor=user.id,
        event_type="BOUNDED_PAPER_GRANT_SIGNED",
        causal_refs=[a.id, a.signed_grant["digest"]],
    )
    return view(a)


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
        canonicalGrant=manifest(a),
        executionStatus=grant_state(a, datetime.now(UTC)),
        schedule="REGULAR_SESSION_MINUTE"
        if a.version in strategy_agent.MINUTE_VERSIONS
        else "NYSE_SESSION_CLOSE"
        if a.version in {scanner.VERSION, scanner.MOMENTUM}
        else "AFTER_FILING_DAY",
        nextCheckAt=a.next_check.isoformat() if a.active else None,
    )


async def change(db, user, account_id, cmd):
    if settings.TRADING_MODE != "PAPER" or settings.ENVIRONMENT not in {"paper", "test"}:
        raise HTTPException(403, {"error": "PAPER_DEPLOYMENT_REQUIRED"})
    if cmd.strategyVersion not in {
        scanner.MOMENTUM,
        scanner.VERSION,
        scanner.sec_yoy.VERSION,
        scanner.sec_yoy.BASIC_VERSION,
        strategy_agent.VERSION,
        strategy_agent.day_breakout.VERSION,
    }:
        raise HTTPException(404, {"error": "STRATEGY_NOT_FOUND"})
    if (
        cmd.requestedLimits
        and cmd.requestedLimits.fundingBasis
        and cmd.strategyVersion != strategy_agent.day_breakout.VERSION
    ):
        raise HTTPException(422, {"error": "DAY_FUNDING_PROFILE_REQUIRED"})
    if cmd.strategyVersion in {strategy_agent.VERSION, scanner.MOMENTUM} and cmd.requestedLimits:
        raise HTTPException(409, {"error": "RESEARCH_ONLY"})
    if cmd.requestedLimits and cmd.strategyVersion == strategy_agent.day_breakout.VERSION:
        from app.services.sec_qualification import require

        if (
            cmd.requestedLimits.entryApproval not in {"OWNER_REVIEW", "DAY_SESSION_AUTO_V1"}
            or cmd.requestedLimits.timedExitPolicy
        ):
            raise HTTPException(422, {"error": "DAY_OWNER_REVIEW_REQUIRED"})
        await require(db, user.scope, cmd.strategyVersion)
    elif (
        cmd.requestedLimits
        and cmd.requestedLimits.entryApproval
        and not cmd.requestedLimits.timedExitPolicy
    ):
        raise HTTPException(422, {"error": "CURRENT_GRANT_TIMED_EXIT_REQUIRED"})
    if cmd.enabled and cmd.strategyVersion == scanner.sec_yoy.BASIC_VERSION and cmd.requestedLimits:
        await basic_enrollment(db, user, account_id)
    if (
        cmd.requestedLimits
        and cmd.requestedLimits.timedExitPolicy
        and cmd.strategyVersion not in {scanner.sec_yoy.VERSION, scanner.sec_yoy.BASIC_VERSION}
    ):
        raise HTTPException(422, {"error": "TIMED_EXIT_STRAT002_ONLY"})
    limits = (
        cmd.requestedLimits.model_dump(mode="json", exclude_none=True)
        if cmd.enabled and cmd.requestedLimits
        else None
    )
    if limits and cmd.requestedLimits.expiresAt <= datetime.now(UTC):
        raise HTTPException(422, {"error": "LIMITS_EXPIRED"})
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
        (
            d.date(),
            close.to_pydatetime() + timedelta(minutes=15)
            if version in {scanner.VERSION, scanner.MOMENTUM}
            else datetime.combine(d.date() + timedelta(days=1), time(0, 15), scanner.ET),
        )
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
    a = await db.scalar(
        select(StrategyActivation)
        .where(
            StrategyActivation.scope == settings.gate_scope,
            StrategyActivation.actor == settings.OWNER_SUBJECT,
            StrategyActivation.mode == "PAPER",
            StrategyActivation.active.is_(True),
            StrategyActivation.next_check <= now,
            StrategyActivation.version.not_in(strategy_agent.MINUTE_VERSIONS),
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
        result = await scanner.scan(
            db, user, scanner.ScanRequest(strategyVersion=a.version, session=day)
        )
        await db.flush()
        batch = await db.get(DeskScan, result["scanId"])
        if (
            a.version in {scanner.sec_yoy.VERSION, scanner.sec_yoy.BASIC_VERSION}
            and batch.selections
        ):
            from app.services import sec_qualification

            try:
                await sec_qualification.require(db, user.scope, a.version, now)
            except HTTPException as exc:
                if exc.detail.get("error") != "STRATEGY_QUALIFICATION_REQUIRED":
                    raise
            else:
                # Only replace the two research-policy vetoes emitted by this
                # SEC scanner. Never remove filing-specific or unknown vetoes.
                evidence = dict(batch.evidence)
                selections = []
                for item in batch.selections:
                    ev = evidence.get(item["signalId"], {})
                    if (
                        item["stage"] == "MATCHED"
                        and item["eligibility"] == "RESEARCH_ONLY"
                        and ev.get("strategyVersion") == a.version
                        and ev.get("vetoes") == ["RESEARCH_ONLY", "ENTRY_POLICY_UNQUALIFIED"]
                    ):
                        item = item | dict(
                            eligibility="ACTIONABLE",
                            reasonCodes=["SEC_FILED_EPS", "REVIEWED_STRATEGY_RELEASE"],
                        )
                        evidence[item["signalId"]] = ev | dict(vetoes=[])
                    selections.append(item)
                batch.selections = selections
                batch.evidence = evidence
        prior = await db.get(DeskScan, previous.scan_id) if previous else None
        old = {s["instrumentId"]: s for s in prior.selections} if prior else {}
        new = {s["instrumentId"]: s for s in batch.selections}
        attempt.scan_id = batch.id
        await db.flush()
        decisions = []
        for s in new.values():
            refs = batch.evidence[s["signalId"]]["citations"]
            # Filing accession URL or PEAD issuer/release key, independent of scan ID and archive hash.
            event_ref = refs[-1] if a.version == scanner.VERSION else refs[0]
            from app.research.decisions import digest

            event_key = digest(
                [a.scope, a.actor, a.mode, a.account_id, a.version, s["instrumentId"], event_ref]
            )
            from app.brokers.alpaca_order_terms import profile_vetoes
            from app.services.strategy_execution_policy import placement_blocks

            # Scan results contain market evidence only. No matched quote is a
            # funding snapshot, and the simple-order probe cannot execute this grant.
            authority = grant_state(a, now)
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
            if a.version in {scanner.sec_yoy.VERSION, scanner.sec_yoy.BASIC_VERSION}:
                from app.services.opening_jobs import enqueue

                if (
                    s["eligibility"] == "ACTIONABLE"
                    and not batch.evidence[s["signalId"]]["vetoes"]
                    and authority == "QUALIFICATION_REQUIRED"
                    and (a.requested_limits or {}).get("timedExitPolicy")
                    == "CURRENT_GRANT_SESSION20_V1"
                ):
                    decisions[-1].update(state="QUEUED", reasonCodes=["AWAITING_OPENING_PREFLIGHT"])
                await enqueue(db, a, attempt, decisions[-1], now)
        attempt.result = dict(
            status="COMPLETE",
            coverage=result["coverage"],
            matched=len(new),
            added=sorted(new.keys() - old.keys()),
            persisted=sorted(new.keys() & old.keys()),
            removed=sorted(old.keys() - new.keys()) if result["coverage"] == "COMPLETE" else [],
            reasons=result["reasonCodes"],
            executionStatus=grant_state(a, now),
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
        if a.version in {scanner.sec_yoy.VERSION, scanner.sec_yoy.BASIC_VERSION}:
            from app.services.issuer_coverage import attempted

            attempt.result = attempt.result | {
                "issuerCoverage": await attempted(db, a.scope, a.mode, day, now)
            }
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
    if a.version in strategy_agent.MINUTE_VERSIONS:
        return await strategy_agent.watchlist(db, a, cursor)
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
