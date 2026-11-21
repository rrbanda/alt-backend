"""AR-001/002/004, BT3: consume reviewed accounting evidence for a scheduled opening.

The source service signs facts, not tickets. This worker has no order transport.
It rechecks DB bindings after network I/O and publishes the risk + quote together.
"""

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Literal
from uuid import UUID

import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.auth import User
from app.brokers.opening_quote import read_opening
from app.config import settings
from app.models.account import Account
from app.models.opening import OpeningJob, OpeningPreflight
from app.models.risk import RiskSnapshot
from app.models.strategy import (
    ActivationRun,
    DeskScan,
    ScanRun,
    Signal,
    Strategy,
    StrategyActivation,
)
from app.research import sec_yoy
from app.services.activations import grant_state
from app.services.household_funding import Book, CashProof, prepare_snapshot
from app.services.opening_jobs import publish_preflight
from app.services.sec_handoff import funded_signal_id
from app.services.sec_sessions import entry_window


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile: Literal["SEC_OPENING_ACCOUNTING_V1"]
    scope: str
    actor: str
    job: str
    event: str
    revision: int = Field(strict=True, ge=1)
    grantDigest: str
    strategy: Literal["STRAT-002-SEC-EPS-YOY.reference-v1", "STRAT-002-SEC-EPS-YOY.basic-iex-v1"]
    account: str
    nativeAccount: str
    asset: UUID
    symbol: str
    primary: Literal["N", "Q"]
    policyRef: str = Field(min_length=1)
    mappingRef: str = Field(min_length=1)
    entryBoundUsd: Decimal = Field(gt=0, max_digits=38, decimal_places=18)
    stopUsd: Decimal = Field(gt=0, max_digits=38, decimal_places=18)
    mandate: str
    sector: str
    fee: Decimal = Field(ge=0, max_digits=38, decimal_places=18)
    issuedAt: AwareDatetime
    expiresAt: AwareDatetime
    books: list[Book] = Field(min_length=1)
    cash: CashProof
    riskFraction: Decimal
    sectorCaps: dict[str, Decimal]
    heatCap: Decimal


def load_packet(job, now):
    if not re.fullmatch("[0-9a-f]{64}", job):
        raise ValueError("INVALID_OPENING_KEY")
    if not settings.OPENING_EVIDENCE_DIR or not settings.OPENING_EVIDENCE_PUBLIC_KEY:
        return None
    try:
        with (Path(settings.OPENING_EVIDENCE_DIR) / (job + ".json")).open("rb") as f:
            raw = f.read(2_000_001)
    except FileNotFoundError:
        return None
    if len(raw) > 2_000_000:
        raise ValueError("OPENING_PACKET_TOO_LARGE")
    try:
        packet = json.loads(raw)
        terms = packet["terms"]
        canonical = rfc8785.dumps(terms)
        key = bytes.fromhex(settings.OPENING_EVIDENCE_PUBLIC_KEY)
        if key in {
            bytes.fromhex(settings.STRATEGY_GRANT_PUBLIC_KEY),
            bytes.fromhex(settings.PAPER_CLS_REVIEW_PUBLIC_KEY),
        }:
            raise ValueError("Independent accounting signer required")
        Ed25519PublicKey.from_public_bytes(key).verify(
            bytes.fromhex(packet["signature"]), canonical
        )
        p = Evidence.model_validate_json(canonical, strict=True)
    except (TypeError, ValueError, KeyError, InvalidSignature):
        raise ValueError("INVALID_SIGNED_OPENING_EVIDENCE") from None
    if (
        p.job != job
        or p.scope != settings.gate_scope
        or p.actor != settings.OWNER_SUBJECT
        or not p.issuedAt <= now < p.expiresAt <= p.issuedAt + timedelta(seconds=60)
    ):
        raise ValueError("OPENING_EVIDENCE_EXPIRED_OR_MISBOUND")
    return p, sha256(canonical).hexdigest()


async def bindings(db, p, now, *, lock=False):
    from app.services.sec_qualification import require

    await require(db, p.scope, p.strategy, now)
    j = await db.get(OpeningJob, p.job, with_for_update=lock)
    if not j or j.state != "QUEUED" or not j.due <= now < j.deadline:
        raise ValueError("OPENING_SLOT_NOT_QUEUED")
    r = await db.get(ActivationRun, j.run_id)
    a = await db.get(StrategyActivation, r.activation_id)
    batch = await db.get(DeskScan, r.scan_id)
    acct = await db.get(Account, p.account)
    if (
        not a
        or not acct
        or not batch
        or j.event != p.event
        or a.account_id != p.account
        or acct.broker_account_ref != p.nativeAccount
        or acct.scope != p.scope
        or acct.disconnected_at
        or a.actor != p.actor
        or a.scope != j.scope
        or a.scope != p.scope
        or batch.scope != p.scope
        or a.version != r.version
        or a.version != p.strategy
        or a.mode != "PAPER"
        or batch.mode != "PAPER"
        or a.revision != r.revision
        or a.revision != p.revision
        or grant_state(a, now) != "QUALIFICATION_REQUIRED"
        or a.signed_grant["digest"] != p.grantDigest
        or p.sector not in p.sectorCaps
    ):
        raise ValueError("OPENING_EVIDENCE_BINDING_MISMATCH")
    match = [s for s in batch.selections if s["signalId"] == j.signal]
    if (
        len(match) != 1
        or match[0]["symbol"] != p.symbol
        or match[0]["eligibility"] != "ACTIONABLE"
        or batch.evidence.get(j.signal, {}).get("vetoes") != []
    ):
        raise ValueError("SEC_FILING_NOT_QUALIFIED")
    sig = await db.scalar(
        select(Signal)
        .join(ScanRun)
        .join(Strategy)
        .where(
            Signal.id == funded_signal_id(batch.id, j.signal, str(p.asset), p.strategy),
            Signal.instrument_id == str(p.asset),
            Signal.display_ticker == p.symbol,
            Signal.eligibility_status == "ELIGIBLE",
            ScanRun.scope == p.scope,
            ScanRun.status == "COMPLETED",
            ScanRun.stale.is_(False),
            Strategy.version == p.strategy,
            Strategy.status == "PAPER_ELIGIBLE",
        )
    )
    if not sig or (sig.proposed_bound, sig.stop_price) != (p.entryBoundUsd, p.stopUsd):
        raise ValueError("QUALIFIED_SIGNAL_REQUIRED")
    return j, a, acct, entry_window(r.session)


async def produce(sessions, job):
    now = datetime.now(UTC)
    packet = await asyncio.to_thread(load_packet, job, now)
    if not packet:
        return False
    p, h = packet
    async with sessions() as db:
        if await db.get(OpeningPreflight, job):
            return False
        _, _, account, window = await bindings(db, p, now)
        if p.strategy == sec_yoy.BASIC_VERSION:
            from app.models.opening import BasicObservation
            from app.services.funded_issuer import Quote

            row = await db.get(BasicObservation, job)
            if not row or not row.outcome:
                return False
            v = row.outcome
            if (
                v.get("state") != "PRICE_CHECK_PASSED"
                or v.get("assetId") != str(p.asset)
                or v.get("symbol") != p.symbol
                or v.get("primary") != p.primary
                or Decimal(v["limit"]) != p.entryBoundUsd
                or Decimal(v["stop"]) != p.stopUsd
            ):
                raise ValueError("BASIC_OBSERVATION_MISMATCH")
            quote = Quote(
                str(p.asset),
                datetime.fromisoformat(v["quoteAt"]),
                *window,
                Decimal(v["openingPrice"]),
                Decimal(v["bid"]),
                Decimal(v["ask"]),
                v["quoteRef"],
            )
        else:
            quote = None
    if quote is None:
        quote = await read_opening(account, str(p.asset), p.symbol, p.primary, window)
    async with sessions.begin() as db:
        now = datetime.now(UTC)
        j, a, _, _ = await bindings(db, p, now, lock=True)
        if await db.get(OpeningPreflight, job):
            return False
        current = load_packet(job, now)
        if not current or current[1] != h:
            raise ValueError("OPENING_EVIDENCE_CHANGED")
        if (
            quote.instrument_id != str(p.asset)
            or (quote.session_open, quote.session_close) != window
            or not p.issuedAt <= quote.observed_at <= now
            or now - quote.observed_at > timedelta(seconds=10)
        ):
            raise ValueError("STALE_OPENING_QUOTE")
        risk = await prepare_snapshot(
            db,
            User(a.actor, None, a.scope),
            account_id=p.account,
            mandate_id=p.mandate,
            books=p.books,
            cash_proof=p.cash,
            policy_ref=p.policyRef + ":" + h,
            risk_fraction=p.riskFraction,
            sector_caps=p.sectorCaps,
            heat_cap=p.heatCap,
        )
        # Check the reconciled, signed position valuations before publishing
        # spendable capacity. The gateway checks fresh native positions again.
        from app.services.paper_balance import check_concentration

        funded_book = next(b for b in p.books if b.account == p.account)
        check_concentration(
            {"equity": funded_book.equity},
            [{"market_value": line.gross} for line in funded_book.holdings],
        )
        # Preserve the oldest bound used by issuance checks, including the
        # qualifying scan. Nothing here can extend the packet's expiry.
        floor = max(j.due, p.expiresAt - timedelta(seconds=60))
        if risk.as_of_utc < floor:
            raise ValueError("STALE_FUNDING_BOOK")
        values = {c.name: getattr(risk, c.name) for c in RiskSnapshot.__table__.columns}
        await db.execute(
            insert(RiskSnapshot).values(**values).on_conflict_do_nothing(index_elements=["id"])
        )
        await publish_preflight(
            db,
            j,
            a,
            risk_id=risk.id,
            sector=p.sector,
            fee=p.fee,
            policy_id=p.policyRef,
            observed_at=floor,
            expires_at=p.expiresAt,
            quote=quote,
        )
    return True


async def cycle(sessions):
    """No public upload route. Absent source packets can arrive until deadline."""
    if settings.TRADING_MODE != "PAPER" or settings.ENVIRONMENT not in {"paper", "test"}:
        raise ValueError("PAPER_DEPLOYMENT_REQUIRED")
    if not settings.OPENING_EVIDENCE_PUBLIC_KEY or not settings.OPENING_EVIDENCE_DIR:
        return
    now = datetime.now(UTC)
    async with sessions() as db:
        ids = (
            await db.scalars(
                select(OpeningJob.id)
                .outerjoin(OpeningPreflight)
                .where(
                    OpeningJob.state == "QUEUED",
                    OpeningJob.scope == settings.gate_scope,
                    OpeningJob.due <= now,
                    OpeningJob.deadline > now,
                    OpeningPreflight.job_id.is_(None),
                )
                .order_by(OpeningJob.deadline, OpeningJob.id)
            )
        ).all()
    for job in ids:
        try:
            await produce(sessions, job)
        except (ValueError, HTTPException) as exc:
            reason = (
                exc.detail.get("error")
                if isinstance(exc, HTTPException) and isinstance(exc.detail, dict)
                else str(exc)
            )
            reason = (
                reason
                if re.fullmatch("[A-Z0-9_]{1,80}", reason or "")
                else "OPENING_EVIDENCE_INVALID"
            )
            async with sessions.begin() as db:
                j = await db.get(OpeningJob, job, with_for_update=True)
                if j and j.state == "QUEUED" and not await db.get(OpeningPreflight, job):
                    run = await db.get(ActivationRun, j.run_id, with_for_update=True)
                    j.state = "BLOCKED"
                    j.reason = reason
                    run.result = run.result | dict(
                        orderDecisions=[
                            d | dict(state="BLOCKED", reasonCodes=[reason])
                            if (d["signalId"], d["eventKey"]) == (j.signal, j.event)
                            else d
                            for d in run.result["orderDecisions"]
                        ]
                    )
