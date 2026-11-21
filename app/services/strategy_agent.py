"""AR-001/006: selection policy, scoped packets, callback acceptance and read projection."""

from datetime import UTC, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select

from app.config import settings
from app.models.strategy import StrategyActivation
from app.models.strategy_agent import AgentRun, Evaluation
from app.research import day_breakout
from app.research.decisions import digest

VERSION = "STRAT-003-ORB.iex-event-v1"
MINUTE_VERSIONS = {VERSION, day_breakout.VERSION}
POLICY = "ISSUER_EVENT_V1"
PROMPT_VERSION = "ISSUER_EVENT_EXCERPTS_V1"
REGISTRY = day_breakout.REGISTRY | dict(
    strategyId=VERSION,
    version=VERSION,
    name="IEX breakout with issuer-event evidence",
    profile=day_breakout.REGISTRY["profile"]
    | dict(scanCadence="SCHEDULED_REGULAR_MINUTE", signalSource="IEX_BREAKOUT_AND_ISSUER_NEWS"),
)


def deny(status, code):
    raise HTTPException(status, {"error": code})


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    verdict: Literal["SUPPORTED", "CONTRADICTED", "INSUFFICIENT_EVIDENCE"]
    explanation: str = Field(min_length=1, max_length=2000)
    evidenceRefs: list[str] = Field(max_length=32)

    @model_validator(mode="after")
    def citations(self):
        if len(self.evidenceRefs) != len(set(self.evidenceRefs)) or (
            self.verdict != "INSUFFICIENT_EVIDENCE" and not self.evidenceRefs
        ):
            raise ValueError("Invalid citations")
        return self


class Result(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    evaluationId: str = Field(min_length=1, max_length=256)
    packetDigest: str = Field(pattern="^[0-9a-f]{64}$")
    finding: Finding


class Failure(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    evaluationId: str = Field(min_length=1, max_length=256)
    packetDigest: str = Field(pattern="^[0-9a-f]{64}$")
    failureCode: Literal[
        "HERMES_TIMEOUT",
        "HERMES_UNAVAILABLE",
        "HERMES_INVALID_RESPONSE",
        "HERMES_INVALID_CITATION",
        "SIGNAL_EXPIRED_DURING_REVIEW",
        "HERMES_VERDICT_LATE",
    ]


def receipt(e):
    return dict(
        evaluationId=e.id,
        runId=e.run,
        signalId=e.signal,
        strategyVersion=VERSION,
        packetDigest=e.packet["packetDigest"],
        status=e.status,
        finding=e.finding if e.status == "ACCEPTED" else None,
        reasonCodes=[e.reason] if e.reason else [],
        newsReview=e.news_review,
        dayExecutionHandoff=e.day_handoff,
    )


def make_packet(run, sid, at, expires, evidence, model):
    eid = digest([run, sid, POLICY])
    p = dict(
        evaluationId=eid,
        runId=run,
        signalId=sid,
        strategyVersion=VERSION,
        policyVersion=POLICY,
        modelVersion=model,
        promptVersion=PROMPT_VERSION,
        asOf=at.isoformat(),
        expiresAt=expires.isoformat(),
        evidence=evidence,
    )
    return p | dict(packetDigest=digest(p))


async def publish(
    db, a_id, revision, slot, baseline, news, now, news_reviews=None, *, news_times=None
):
    a = await db.get(StrategyActivation, a_id, with_for_update=True)
    if (
        not a
        or not a.active
        or a.version not in MINUTE_VERSIONS
        or a.revision != revision
        or a.scope != settings.gate_scope
        or a.actor != settings.OWNER_SUBJECT
        or a.mode != "PAPER"
    ):
        return None
    rid = digest([a.scope, a.id, a.revision, a.version, slot.isoformat()])
    if baseline.get("observationKind") != "ON_DEMAND":
        raise ValueError("Only scheduled observations")
    at = datetime.fromisoformat(baseline["asOf"])
    if at.replace(second=0, microsecond=0) != slot:
        return None
    run = AgentRun(
        id=rid,
        scope=a.scope,
        activation=a.id,
        revision=a.revision,
        slot=slot,
        baseline=baseline | dict(selectionVersion=a.version),
    )
    if await db.get(AgentRun, rid):
        return rid
    rules = a.version == day_breakout.VERSION
    if rules:
        from app.services import day_execution
        from app.services.day_universe import DayUniverse

        snap = (baseline.get("universeSnapshot") or {}).get("id")
        universe = await db.get(DayUniverse, snap) if snap else None
        members = (
            {m["symbol"]: m["assetId"] for m in universe.members}
            if universe
            and (
                universe.scope == a.scope
                and universe.version == a.version
                and universe.day == slot.astimezone(ZoneInfo("America/New_York")).date()
            )
            else {}
        )
        frozen = {}
        for i in baseline["items"]:
            if i["state"] != "CONFIRMED":
                continue
            try:
                c = day_execution.rules_terms(
                    run, i, members[i["symbol"]], now, day_breakout.windows(universe.day)[-1]
                )
                frozen[i["signalId"]] = dict(
                    profile=day_execution.PROFILE,
                    terms=c,
                    executionAuthority="NONE",
                    reasonCodes=["DAY_EXECUTION_STUDY_REQUIRED", "DAY_GATEWAY_RELEASE_REQUIRED"],
                )
            except (IndexError, KeyError, TypeError, ValueError, ArithmeticError):
                frozen[i["signalId"]] = dict(
                    profile=day_execution.PROFILE,
                    terms=None,
                    executionAuthority="NONE",
                    reasonCodes=["DAY_EXECUTION_INPUT_INVALID_OR_EXPIRED"],
                )
        run.baseline = run.baseline | dict(rulesHandoffs=frozen)
    db.add(run)
    a.next_check = slot + timedelta(minutes=1)
    await db.flush()
    if rules:
        from app.models.day_review import FundingDelivery

        if a.signed_grant and (a.requested_limits or {}).get("entryApproval") in {
            "OWNER_REVIEW",
            "DAY_SESSION_AUTO_V1",
        }:
            for sid, handoff in frozen.items():
                if c := handoff["terms"]:
                    db.add(
                        FundingDelivery(
                            run_id=rid,
                            sid=sid,
                            scope=a.scope,
                            deadline=datetime.fromisoformat(c["entryExpiresAt"]),
                            state="QUEUED",
                        )
                    )
            await db.flush()
        return rid
    for item in baseline["items"]:
        if item["state"] != "CONFIRMED":
            continue
        expires = datetime.fromisoformat(item["expiresAt"])
        ev = news.get(item["symbol"], [])
        review = (news_reviews or {}).get(item["symbol"])
        sid = digest([rid, item["signalId"]])
        p = make_packet(rid, sid, at, expires, ev, settings.HERMES_MODEL or "UNCONFIGURED")
        status, reason = (
            ("EXPIRED", "SIGNAL_EXPIRED")
            if expires <= now
            else (
                ("FAILED", review["outcome"] if review else "ISSUER_NEWS_UNAVAILABLE")
                if not ev
                else ("FAILED", "HERMES_NOT_CONFIGURED")
                if not settings.HERMES_MODEL
                else ("QUEUED", None)
            )
        )
        db.add(
            Evaluation(
                id=p["evaluationId"],
                run=rid,
                signal=sid,
                packet=p,
                expires=expires,
                status=status,
                reason=reason,
                news_review=review,
                news_ready_at=(news_times or {}).get(item["symbol"]),
            )
        )
    await db.flush()
    return rid


async def bound(db, user, run, sid, lock=False):
    j = await db.get(AgentRun, run)
    if not j or j.scope != user.scope:
        deny(404, "STRATEGY_RUN_NOT_FOUND")
    a = await db.get(StrategyActivation, j.activation, with_for_update=lock)
    if not a or a.actor != settings.OWNER_SUBJECT or a.scope != user.scope or a.mode != "PAPER":
        deny(404, "STRATEGY_RUN_NOT_FOUND")
    e = await db.get(Evaluation, digest([run, sid, POLICY]), with_for_update=lock)
    if not e:
        deny(404, "STRATEGY_EVALUATION_NOT_FOUND")
    return j, a, e


async def current(db, j, a, e):
    latest = await db.scalar(
        select(AgentRun.id)
        .where(AgentRun.activation == a.id, AgentRun.revision == j.revision)
        .order_by(AgentRun.slot.desc())
        .limit(1)
    )
    return a.active and a.version == VERSION and a.revision == j.revision and latest == j.id


async def accept(db, user, run, sid, body):
    j, a, e = await bound(db, user, run, sid, True)
    if e.id != body.evaluationId or e.packet["packetDigest"] != body.packetDigest:
        deny(409, "PACKET_BINDING_CONFLICT")
    if isinstance(body, Failure):
        code = body.failureCode
        expired = code in {"SIGNAL_EXPIRED_DURING_REVIEW", "HERMES_VERDICT_LATE"}
        if e.reason == code and e.claimed and e.status in {"FAILED", "EXPIRED"}:
            return receipt(e)
        if not e.claimed or not (
            e.status == "DISPATCHED" or (e.status == "EXPIRED" and e.reason == "SIGNAL_EXPIRED")
        ):
            deny(409, "EVALUATION_RESULT_CONFLICT")
        if expired and datetime.now(UTC) < e.expires:
            deny(409, "DEADLINE_NOT_REACHED")
        e.status = "EXPIRED" if expired or datetime.now(UTC) >= e.expires else "FAILED"
        e.reason = code
        await db.flush()
        return receipt(e)
    value = body.finding.model_dump()
    if e.status == "ACCEPTED":
        if e.finding != value:
            deny(409, "EVALUATION_RESULT_CONFLICT")
        return receipt(e)
    if (
        e.status != "DISPATCHED"
        or not e.claimed
        or not await current(db, j, a, e)
        or datetime.now(UTC) >= e.expires
    ):
        deny(409, "EVALUATION_NOT_CURRENT")
    if not set(body.finding.evidenceRefs) <= {v["ref"] for v in e.packet["evidence"]}:
        deny(422, "EVIDENCE_REF_OUTSIDE_PACKET")
    if body.finding.verdict == "SUPPORTED":
        from zoneinfo import ZoneInfo
        from app.services import day_execution
        from app.services.day_universe import DayUniverse

        baseline = j.baseline
        candidates = [
            i
            for i in baseline["items"]
            if i.get("signalId") and digest([j.id, i["signalId"]]) == sid
        ]
        source = (baseline.get("universeSnapshot") or {}).get("id")
        universe = await db.get(DayUniverse, source) if source else None
        session = j.slot.astimezone(ZoneInfo("America/New_York")).date()
        handoff = dict(
            profile=day_execution.PROFILE,
            executionAuthority="NONE",
            terms=None,
            reasonCodes=["DAY_SOURCE_OR_IDENTITY_UNVERIFIED"],
        )
        if (
            universe
            and universe.scope == j.scope
            and universe.day == session
            and len(candidates) == 1
            and baseline.get("strategyVersion") == day_breakout.VERSION
            and universe.version == day_breakout.VERSION
        ):
            i = candidates[0]
            member = [r for r in universe.members if r["symbol"] == i["symbol"]]
            calendar = day_breakout.windows(session)
            if len(member) == 1 and calendar:
                try:
                    handoff["terms"] = day_execution.terms(
                        j, i, e.packet, member[0]["assetId"], datetime.now(UTC), calendar[-1]
                    )
                    handoff["reasonCodes"] = [
                        "DAY_EXECUTION_STUDY_REQUIRED",
                        "DAY_GATEWAY_RELEASE_REQUIRED",
                    ]
                except (KeyError, TypeError, ValueError, ArithmeticError):
                    handoff["reasonCodes"] = ["DAY_EXECUTION_INPUT_INVALID_OR_EXPIRED"]
        e.day_handoff = handoff
    if datetime.now(UTC) >= e.expires:
        deny(409, "EVALUATION_NOT_CURRENT")
    e.status = "ACCEPTED"
    e.finding = value
    e.reason = "ISSUER_EVENT_" + body.finding.verdict
    await db.flush()
    return receipt(e)


def selection_version():
    from sqlalchemy import func

    return func.coalesce(AgentRun.baseline["selectionVersion"].as_string(), VERSION)


def run_query(a):
    q = select(AgentRun).where(
        AgentRun.activation == a.id, AgentRun.scope == a.scope, selection_version() == a.version
    )
    return (q.where(AgentRun.revision == a.revision) if a.active else q).order_by(
        AgentRun.slot.desc()
    )


async def project(db, a, run, now):
    from collections import Counter
    from app.services.day_universe import DayUniverse

    baseline = run.baseline
    rules = a.version == day_breakout.VERSION
    qualified = False
    if rules and a.active:
        from app.services import sec_qualification

        if a.version in sec_qualification.RELEASES:
            try:
                await sec_qualification.require(db, a.scope, a.version)
                qualified = True
            except HTTPException as exc:
                if exc.detail.get("error") != "STRATEGY_QUALIFICATION_REQUIRED":
                    raise
    snapshot = (baseline.get("universeSnapshot") or {}).get("id")
    universe = await db.get(DayUniverse, snapshot) if snapshot else None
    assets = (
        {r["symbol"]: r["assetId"] for r in universe.members}
        if universe
        and universe.scope == run.scope
        and universe.day == run.slot.astimezone(ZoneInfo("America/New_York")).date()
        else {}
    )
    jobs = {
        e.signal: e
        for e in (await db.scalars(select(Evaluation).where(Evaluation.run == run.id))).all()
    }
    reasons = set(baseline.get("reasonCodes", []))
    rows = []
    unknown = 0
    accepted = 0
    current_count = 0
    reviewed = Counter()
    failed = bool(reasons) and not baseline["items"]
    for i in baseline["items"]:
        state = i["state"]
        why = i["reason"] if "reason" in i else state
        if state == "UNAVAILABLE":
            unknown += 1
            reasons.add(why)
            continue
        if state not in {"CONFIRMED", "INVALIDATED"} and why not in {
            "VOLUME_BELOW_THRESHOLD",
            "QUOTE_DOES_NOT_CONFIRM",
        }:
            continue
        sid = (
            i["signalId"]
            if rules and state == "CONFIRMED"
            else digest([run.id, i.get("signalId") or ["candidate", i["symbol"]]])
        )
        ev = jobs.get(sid)
        expiry = (
            datetime.fromisoformat(i["expiresAt"])
            if rules and state == "CONFIRMED"
            else ev.expires
            if ev
            else run.slot + timedelta(minutes=1)
        )
        stage = "FORMING"
        codes = [why]
        evidence = None
        if state == "INVALIDATED":
            stage = "INVALIDATED"
        elif state == "CONFIRMED":
            if rules:
                stage = "SUPPORTED"
                accepted += 1
            elif ev is None:
                stage = "BLOCKED"
                codes = ["EVALUATION_MISSING"]
            elif ev.status == "ACCEPTED":
                stage = "SUPPORTED" if ev.finding["verdict"] == "SUPPORTED" else "NOT_SUPPORTED"
                codes = [ev.reason]
                accepted += int(stage == "SUPPORTED")
            elif ev.status in {"QUEUED", "DISPATCHED"}:
                stage = "PENDING_EVIDENCE"
                codes = ["AGENT_REVIEW_PENDING"]
            else:
                stage = "BLOCKED"
                codes = [ev.reason or ev.status]
            if ev:
                evidence = dict(
                    signalId=sid,
                    snapshotId=ev.packet["packetDigest"],
                    strategyVersion=VERSION,
                    observedAt=baseline["asOf"],
                    conditions=[],
                    vetoes=["RESEARCH_ONLY"],
                    citations=(ev.finding or {}).get("evidenceRefs", []),
                    commentary=(ev.finding or {}).get("explanation"),
                )
        is_current = a.active and now < expiry
        current_count += int(stage == "SUPPORTED" and is_current)
        reviewed[stage] += 1
        asset = assets.get(i["symbol"]) or i.get("instrumentId")
        if not asset:
            codes.append("FROZEN_ASSET_ID_UNAVAILABLE")
        if not is_current:
            codes.append("PAUSED" if not a.active else "SIGNAL_EXPIRED")
        reasons.update(codes)
        rows.append(
            dict(
                signalId=sid,
                instrumentId=asset,
                symbol=i["symbol"],
                previousStage=None,
                stage="INVALIDATED"
                if not is_current or stage in {"INVALIDATED", "BLOCKED", "NOT_SUPPORTED"}
                else "MATCHED"
                if stage == "SUPPORTED"
                else "CONFIRMING",
                decisionStage=stage,
                isCurrent=is_current,
                eligibility="ACTIONABLE"
                if qualified
                and is_current
                and (baseline.get("rulesHandoffs", {}).get(sid) or {}).get("terms")
                else "RESEARCH_ONLY",
                reasonCodes=codes,
                orderStatus="NO_ORDER",
                ticketId=None,
                orderId=None,
                positionId=None,
                **({"agentEvaluation": receipt(ev)} if ev else {}),
                expiresAt=expiry,
                evidence=evidence,
                measurements=i.get("evidence", {}),
            )
        )
    partial = unknown > 0 or failed or any(s in reviewed for s in ("BLOCKED", "PENDING_EVIDENCE"))
    coverage = "UNAVAILABLE" if failed else "PARTIAL" if partial else "COMPLETE"
    counts = dict(
        scanned=len(baseline["items"]),
        evaluated=len(baseline["items"]) - unknown,
        unavailable=unknown,
        watchlist=len(rows),
        supportedAtRun=accepted,
        currentMatches=current_count,
    )
    outcome = (
        "PAUSED"
        if not a.active
        else "MATCHES"
        if current_count
        else "UNAVAILABLE"
        if failed or unknown == len(baseline["items"]) and unknown
        else "CANDIDATES"
        if rows
        else "NO_MATCHES"
    )
    message = f"{counts['evaluated']} of {counts['scanned']} symbols evaluated; {unknown} unavailable. {len(rows)} watchlist candidates, {current_count} current supported matches."
    if failed:
        message = "Scan unavailable: " + ", ".join(sorted(reasons)) + "."
    if not a.active:
        message = "Paused. Historical observation: " + message
    return (
        rows,
        dict(
            source="SCHEDULED",
            outcome=outcome,
            session=run.slot.date(),
            itemsScanId=run.id,
            itemsSession=run.slot.date(),
            evaluated=None if failed else counts["evaluated"],
            matched=None if failed else current_count,
            counts=counts,
            reasonCodes=sorted(reasons),
            message=message,
        ),
        coverage,
    )


async def watchlist(db, a, cursor):
    run = await db.scalar(run_query(a).limit(1))
    if not run:
        deny(503, "FIRST_SCHEDULED_SCAN_PENDING")
    rows, summary, coverage = await project(db, a, run, datetime.now(UTC))
    if cursor:
        ids = [r["signalId"] for r in rows]
        if cursor not in ids:
            deny(400, "INVALID_CURSOR")
        rows = rows[ids.index(cursor) + 1 :]
    return dict(
        accountId=a.account_id,
        mode=a.mode,
        strategyVersion=a.version,
        scanStatus="FAILED" if coverage == "UNAVAILABLE" else coverage,
        observedAt=run.baseline["asOf"],
        lastSuccessfulScanAt=run.baseline["asOf"] if coverage == "COMPLETE" else None,
        items=rows[:100],
        nextCursor=rows[99]["signalId"] if len(rows) > 100 else None,
        strategyResult=summary,
    )


async def history(db, a):
    out = []
    now = datetime.now(UTC)
    for run in (await db.scalars(run_query(a).limit(30))).all():
        _, s, coverage = await project(db, a, run, now)
        out.append(
            dict(
                runId=run.id,
                session=run.slot.date(),
                observedAt=run.baseline["asOf"],
                scanId=run.id,
                status="FAILED" if coverage == "UNAVAILABLE" else "COMPLETE",
                coverage=coverage,
                matched=s["matched"],
                counts=s["counts"],
                added=[],
                persisted=[],
                removed=[],
                reasons=s["reasonCodes"],
                executionStatus="SCAN_ONLY",
                orderDecisions=[],
            )
        )
    return out
