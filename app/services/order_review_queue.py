"""AR-001/002/004: one account-level read of the published selection and review tickets."""

from datetime import UTC, datetime
from fastapi import HTTPException
from sqlalchemy import select

from app.models.opening import OpeningJob
from app.models.strategy import ActivationRun
from app.research import sec_yoy
from app.services import activations, sec_qualification, strategy_review, ticket_service as ts
from app.services.account_service import require_account


async def read_queue(db, user, account_id, cursor, scan_id):
    account = await require_account(db, account_id, user.scope)
    a = await activations.selected(db, user, account_id)
    if not a:
        ts.deny("SELECT_ACCOUNT_STRATEGY")
    if cursor and not scan_id:
        ts.deny("QUEUE_SCAN_ID_REQUIRED", 400)
    page = await activations.watchlist(db, a, cursor)
    result = page["strategyResult"]
    source = result["itemsScanId"]
    if scan_id and scan_id != source:
        ts.deny("STRATEGY_RUN_CHANGED")
    rows = page["items"]
    jobs = {}
    if rows and a.active and a.version in {sec_yoy.VERSION, sec_yoy.BASIC_VERSION} and source:
        jobs = {
            j.signal: j
            for j in (
                await db.scalars(
                    select(OpeningJob)
                    .join(ActivationRun, ActivationRun.id == OpeningJob.run_id)
                    .where(
                        OpeningJob.scope == user.scope,
                        ActivationRun.activation_id == a.id,
                        ActivationRun.revision == a.revision,
                        ActivationRun.version == a.version,
                        ActivationRun.scan_id == source,
                        OpeningJob.signal.in_([r["signalId"] for r in rows]),
                    )
                )
            ).all()
        }
    out = []
    for row in rows:
        sid = row["signalId"]
        j = jobs.get(sid)
        state = "BLOCKED"
        terms = None
        if not a.active:
            reason = "ACTIVATION_PAUSED"
        elif result["outcome"] == "UNAVAILABLE" and page["scanStatus"] == "FAILED":
            reason = "LATEST_SCAN_FAILED"
        elif account.disconnected_at:
            reason = "ACCOUNT_DISCONNECTED"
        elif row.get("isCurrent") is False or row["stage"] == "INVALIDATED":
            if "SIGNAL_EXPIRED" in row["reasonCodes"] or row.get("isCurrent") is False:
                state, reason = "EXPIRED", "SIGNAL_EXPIRED"
            else:
                reason = (row["reasonCodes"] or ["SIGNAL_INVALIDATED"])[0]
        elif row.get("decisionStage") in {
            "FORMING",
            "PENDING_EVIDENCE",
            "BLOCKED",
            "NOT_SUPPORTED",
        }:
            reason = (row["reasonCodes"] or ["SIGNAL_NOT_CONFIRMED"])[0]
        elif (
            a.version == strategy_review.strategy_agent.day_breakout.VERSION
            and row["stage"] == "MATCHED"
        ):
            from app.services.day_review import prepare

            try:
                terms = await prepare(db, user, account_id, sid, read_only=True)
                state, reason = "READY_TO_APPROVE", "FUNDED_TICKET_READY"
            except HTTPException as exc:
                reason = exc.detail["error"]
                if reason == "TICKET_ALREADY_CLOSED":
                    state = "CLOSED"
                elif reason in {"SIGNAL_EXPIRED", "TICKET_OR_EVIDENCE_EXPIRED"}:
                    state = "EXPIRED"
        elif row["eligibility"] != "ACTIONABLE":
            reason = (
                "STRATEGY_NOT_PAPER_ELIGIBLE"
                if row["eligibility"] == "RESEARCH_ONLY"
                else "SIGNAL_NOT_ACTIONABLE"
            )
        elif not j:
            reason = "SCOPED_SCHEDULED_SIGNAL_REQUIRED"
        elif j.state == "TICKET_AUTHORIZED":
            state, reason = "CLOSED", "TICKET_ALREADY_CLAIMED"
        elif j.state == "BLOCKED":
            reason = j.reason or "OPENING_BLOCKED"
        elif j.state != "TICKET_REVIEWABLE" or not j.ticket_id:
            if datetime.now(UTC) >= j.deadline:
                state, reason = "EXPIRED", "OPENING_WINDOW_MISSED"
            else:
                reason = "AWAITING_FUNDED_TICKET"
        else:
            try:
                if (a.requested_limits or {}).get("entryApproval") != "OWNER_REVIEW":
                    ts.deny("OWNER_REVIEW_GRANT_REQUIRED")
                if await ts.locked_gate(db, user.scope) != "OPEN":
                    ts.deny("TRADING_GATE_CLOSED")
                await sec_qualification.require(db, user.scope, a.version)
                terms = await strategy_review.existing_terms(db, user, account_id, sid, j)
                state, reason = "READY_TO_APPROVE", "FUNDED_TICKET_READY"
            except HTTPException as e:
                reason = e.detail["error"]
                if reason == "TICKET_OR_EVIDENCE_EXPIRED":
                    state = "EXPIRED"
                if reason == "TICKET_ALREADY_CLOSED":
                    state = "CLOSED"
        handoff = (row.get("agentEvaluation") or {}).get("dayExecutionHandoff")
        if a.version == strategy_review.strategy_agent.day_breakout.VERSION and source:
            from app.models.strategy_agent import AgentRun

            run = await db.get(AgentRun, source)
            handoff = (run.baseline.get("rulesHandoffs") or {}).get(sid) if run else None
        handoff_reasons = (handoff or {}).get("reasonCodes", []) if not terms else []
        out.append(
            dict(
                signalId=sid,
                symbol=row["symbol"],
                strategyInstrumentId=row["instrumentId"],
                disposition=state,
                reasonCodes=list(dict.fromkeys([reason, *row["reasonCodes"], *handoff_reasons])),
                **({"dayExecutionHandoff": handoff} if handoff else {}),
                ticketId=terms["ticketId"] if terms else j.ticket_id if j else row.get("ticketId"),
                ticket=terms,
            )
        )
    return dict(
        accountId=account_id,
        strategyVersion=a.version,
        mode=a.mode,
        observedAt=page["observedAt"],
        scanStatus=page["scanStatus"],
        strategyResult=result,
        items=out,
        nextCursor=page["nextCursor"],
    )
