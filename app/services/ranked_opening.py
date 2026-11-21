"""AR-001/002/004: owner-attested and server-signed ALT-MOM Paper opportunity set."""

from datetime import UTC, datetime, time, timedelta
from decimal import ROUND_FLOOR
from decimal import Decimal as D
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from fastapi import HTTPException
from pydantic import Field
from sqlalchemy import select

from app.config import settings
from app.models.account import Account
from app.models.gate import TradingGate
from app.models.mandate import Mandate
from app.models.momentum_worker import MomentumRunPosition as Position
from app.models.ranked_opening import RankedOpening
from app.models.strategy import ActivationRun, DeskScan, StrategyActivation
from app.models.ticket import EnrolledSigner
from app.research import alt_mom as m
from app.research.decisions import Frozen, digest
from app.services import bracket_certification as cert
from app.services import ticket_service as ts
from app.services.momentum_archive import Archive

PROFILE = "ALT_MOM_RANKED_OPENING_PAPER_V1"
VERSION = "ALT-MOM-01.1.0.0"
EXISTING_BRACKET = "ALT_MOM_EXISTING_ACCOUNT_BRACKET_V1"


def existing_bracket_terms(mode=EXISTING_BRACKET):
    """Part of the immutable owner/server signing payload, never an adapter command."""
    return dict(
        purpose="RANKED_PAPER_EXECUTION"
        if mode == cert.EXECUTION
        else "PREPARATION_ONLY_NO_DISPATCH",
        accountProfile="EXISTING_ALPACA_PAPER",
        entry="FULLY_PAID_LIMIT_BRACKET_GTC_REGULAR_SESSION",
        takeProfit="SIGNED_LIMIT_GTC",
        stopLoss="SIGNED_STOP_MARKET_GTC",
        residualParent="CANCEL_AT_10_ET_RECONCILE",
        partialFill="HELD_CHILD_IS_NOT_PROTECTION",
        recovery="TERMINAL_PARENT_AND_CHILDREN_ONLY_OCO_AT_ORIGINAL_PRICES_FOR_VERIFIED_REMAINDER",
        timeExit="SESSION_15_OR_EARNINGS_CLOSE_MINUS_15_CUTOFF_5",
        exitOwnership="CANCEL_OWNED_EXITS_RECONCILE_BEFORE_SELL",
        unknown="LOOKUP_OR_FREEZE_NO_REPLAY",
        externalHoldings="NO_AUTHORITY",
    )


def existing_bracket_mandate(md, owner, desk, account, mode, now):
    expected = {"procedure": mode, "desk": desk, "nativeAccount": account}
    if mode == cert.EXECUTION:
        ref = cert.reference(settings.gate_scope, desk, account, now)
        if not ref:
            return False
        expected["riskCertification"] = ref
    return bool(
        md
        and md.confirmed_by == owner == settings.OWNER_SUBJECT
        and md.confirmed_at
        and md.desk_terms
        and desk in md.desk_terms.get("accountIds", [])
        and md.desk_terms.get("momentumOpeningProcedure") == expected
        and account
        and not settings.INSTALLATION_ID.startswith("momentum-native-")
        and not settings.MOMENTUM_NATIVE_ACCOUNT_ID
    )


async def require_frozen_preparation(db):
    # Inspect the persisted gate, not an effective freeze due to an unrelated incident.
    state = await db.scalar(
        select(TradingGate.gate_status)
        .where(
            TradingGate.environment == settings.ENVIRONMENT,
            TradingGate.installation_id == settings.INSTALLATION_ID,
        )
        .with_for_update(read=True)
    )
    if state != "FROZEN":
        ts.deny("EXISTING_BRACKET_FROZEN_GATE_REQUIRED")


class Limits(Frozen):
    maxOrderUsd: D = Field(gt=0, max_digits=18, decimal_places=2)
    maxOrderRiskUsd: D = Field(gt=0, max_digits=18, decimal_places=2)
    totalUsd: D = Field(gt=0, max_digits=18, decimal_places=2)
    totalRiskUsd: D = Field(gt=0, max_digits=18, decimal_places=2)
    maxPositions: int = Field(gt=0, le=5, strict=True)
    maxSectorFraction: D = Field(gt=0, le=D(".35"))
    maxShares: int = Field(gt=0, le=10000000, strict=True)


def paper_scope(scope):
    if (
        settings.TRADING_MODE != "PAPER"
        or settings.ENVIRONMENT not in {"test", "paper"}
        or scope != settings.gate_scope
    ):
        ts.deny("PAPER_SCOPE_REQUIRED", 403)


def archive(day, *, complete=False):
    if not settings.ALT_MOM_SCAN_ARCHIVE:
        ts.deny("MOM_ARCHIVE_UNAVAILABLE")
    try:
        with (Path(settings.ALT_MOM_SCAN_ARCHIVE) / (str(day) + ".json")).open("rb") as f:
            raw = f.read(128 * 1024 * 1024 + 1)
        if len(raw) > 128 * 1024 * 1024:
            raise ValueError()
        a = Archive.model_validate_json(raw)
        if a.batch.session != day or (complete and not a.universeComplete) or (
            settings.ENVIRONMENT == "paper" and a.evidenceClass != "PROVIDER_ARCHIVE"
        ):
            raise ValueError()
        return a.batch
    except (OSError, ValueError):
        ts.deny("MOM_ARCHIVE_UNAVAILABLE")


def canonical(b):
    return rfc8785.dumps([PROFILE, b])


async def draft(db, user, desk, limits, *, clock=None):
    from app.momentum_worker import RELEASES

    paper_scope(user.scope)
    now = (clock or (lambda: datetime.now(UTC)))()
    act = await db.scalar(
        select(StrategyActivation)
        .where(
            StrategyActivation.scope == user.scope,
            StrategyActivation.actor == user.id,
            StrategyActivation.mode == "PAPER",
            StrategyActivation.account_id == desk,
            StrategyActivation.active.is_(True),
            StrategyActivation.version == VERSION,
        )
        .with_for_update()
    )
    if not act:
        ts.deny("SELECT_ACTIVE_MOMENTUM_STRATEGY")
    acct = await db.get(Account, desk)
    if (
        not acct
        or acct.scope != user.scope
        or acct.disconnected_at
        or not acct.broker_account_ref
        or acct.method != "BROKER_READ"
        or acct.provider != "ALPACA"
    ):
        ts.deny("PAPER_ACCOUNT_REQUIRED")
    run = await db.scalar(
        select(ActivationRun)
        .where(
            ActivationRun.activation_id == act.id,
            ActivationRun.version == VERSION,
            ActivationRun.revision == act.revision,
        )
        .order_by(ActivationRun.session.desc())
        .limit(1)
    )
    if not run or not run.scan_id:
        ts.deny("MOM_PUBLISHED_RUN_REQUIRED")
    source = await db.get(DeskScan, run.scan_id)
    batch = archive(run.session)
    scan = m.scan(batch)
    if (
        not source
        or source.scope != user.scope
        or source.mode != "PAPER"
        or source.session != run.session
        or [r["signalId"] for r in source.selections] != [r["signalId"] for r in scan["ranked"]]
    ):
        ts.deny("MOM_SOURCE_CONFLICT")
    if not scan["ranked"]:
        ts.deny("NO_ELIGIBLE_BREAKOUT")
    cal = m.schedule(batch.session, batch.session)
    ds = sorted(d for d in cal if d > batch.session)
    opens = datetime.combine(ds[0], time(9, 30), m.ET)
    if not batch.decisionAt <= now < opens:
        ts.deny("PRIOR_CLOSE_APPROVAL_WINDOW_REQUIRED")
    md = await db.scalar(
        select(Mandate)
        .where(Mandate.scope == user.scope)
        .order_by(Mandate.revision.desc())
        .limit(1)
    )
    if not md or not md.confirmed_by or not md.desk_terms:
        ts.deny("CONFIRMED_MANDATE_REQUIRED")
    if desk not in md.desk_terms.get("accountIds", []) or D(md.desk_terms["cashReserveUsd"]) < 0:
        ts.deny("ACCOUNT_OUTSIDE_MANDATE")
    # Capability must be an independently reviewed deployment pin, never inferred from the UI.
    dedicated = settings.INSTALLATION_ID.startswith("momentum-native-")
    if dedicated:
        from app.models.native_ledger import NativeOpening
        from app.services.native_equity import binding

        base = await db.get(NativeOpening, binding())
        if (
            not base
            or base.scope != user.scope
            or base.desk != desk
            or base.native != acct.broker_account_ref
        ):
            ts.deny("VERIFIED_DEDICATED_BASELINE_REQUIRED")
    requested = "momentumOpeningProcedure" in md.desk_terms
    mode = EXISTING_BRACKET
    if requested:
        request = md.desk_terms["momentumOpeningProcedure"]
        mode = request.get("procedure") if isinstance(request, dict) else None
        if mode not in {EXISTING_BRACKET, cert.EXECUTION} or not existing_bracket_mandate(
            md, user.id, desk, acct.broker_account_ref, mode, now
        ):
            ts.deny("EXACT_EXISTING_BRACKET_MANDATE_REQUIRED")
        if mode == EXISTING_BRACKET:
            await require_frozen_preparation(db)
    eligible_modes = (
        (mode,) if requested else ("NATIVE_BRACKET_V1",) if dedicated else ("PER_FILL", "AGGREGATE")
    )
    modes = [
        (mode, RELEASES.get((user.scope, acct.broker_account_ref, mode))) for mode in eligible_modes
    ]
    released = next(((mode, ref) for mode, ref in modes if ref), None)
    if not released:
        ts.deny("MOM_PAPER_PROCEDURE_RELEASE_REQUIRED")
    if released[0] == "AGGREGATE" and not (
        type(md.desk_terms.get("momentumResizeSeconds")) is int
        and md.desk_terms["momentumResizeSeconds"] > 0
    ):
        ts.deny("BOUNDED_RESIZE_WINDOW_REQUIRED")
    ranked = ranked_terms(scan, md, limits)
    nonce = str(uuid4())
    rid = str(uuid4())
    body = dict(
        profile=PROFILE,
        environment=settings.ENVIRONMENT,
        mode="PAPER",
        scope=user.scope,
        owner=user.id,
        account=acct.broker_account_ref,
        desk=desk,
        activation=act.id,
        revision=act.revision,
        run=run.id,
        scan=source.id,
        source=scan["sourceDigest"],
        strategy=m.ID,
        version=m.VERSION,
        config=scan["configDigest"],
        execution=mode if requested else m.EXECUTION_PROFILE,
        ranked=ranked,
        sourceSession=str(batch.session),
        session=str(ds[0]),
        open=opens.replace(minute=45).isoformat(),
        cancel=opens.replace(hour=10, minute=0).isoformat(),
        approvalDeadline=opens.isoformat(),
        expiresAt=cal[ds[0]].isoformat(),
        managementUntil=cal[ds[14]].isoformat(),
        nonce=nonce,
        revocationId=rid,
        limits=limits.model_dump(mode="json"),
        groupMode=released[0],
        release=released[1],
        resizeSeconds=md.desk_terms.get("momentumResizeSeconds")
        if released[0] == "AGGREGATE"
        else None,
        mandateRevision=md.revision,
        mandateDigest=digest(md.desk_terms),
    )
    if requested:
        body["procedureTerms"] = existing_bracket_terms(mode)
        if mode == cert.EXECUTION:
            body["riskCertification"] = request["riskCertification"]
    grant = RankedOpening(
        id=rid,
        scope=user.scope,
        account_id=desk,
        session=ds[0],
        body=body,
        revoked=False,
        state="DRAFT",
    )
    if await db.scalar(
        select(RankedOpening.id).where(
            RankedOpening.scope == user.scope,
            RankedOpening.account_id == desk,
            RankedOpening.session == ds[0],
        )
    ):
        ts.deny("SESSION_AUTHORIZATION_ALREADY_EXISTS")
    db.add(grant)
    await db.flush()
    return view(grant)


def ranked_terms(scan, md, limits):
    ranked = []
    for i, r in enumerate(scan["ranked"]):
        asset = r["assetId"]
        meta = (md.desk_terms.get("dayInstrumentTerms") or {}).get(asset, {})
        if not all(meta.get(k) for k in ("sector", "sectorRef", "feeUsd", "feeRef", "tickUsd")):
            ts.deny("MOM_INSTRUMENT_TERMS_REQUIRED")
        close = D(r["measurements"]["close"])
        atr = D(r["measurements"]["atr14"])
        tick = D(meta["tickUsd"])
        fee = D(meta["feeUsd"])
        if not tick.is_finite() or tick <= 0 or not fee.is_finite() or fee < 0:
            ts.deny("INVALID_INSTRUMENT_TERMS")
        limit = (close * D("1.005") / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
        try:
            lim, stop, target = m.planned_prices(close, atr, limit, limit, tick)
            qty = max(
                0,
                min(
                    limits.maxShares,
                    int((limits.maxOrderUsd - fee) / lim),
                    int(limits.maxOrderRiskUsd / (lim - stop)),
                ),
            )
        except ValueError:
            lim, stop, target, qty = limit, None, None, 0
        ranked.append(
            dict(
                rank=i + 1,
                signalId=r["signalId"],
                asset=asset,
                symbol=r["ticker"],
                limit=str(lim),
                stop=str(stop) if stop else None,
                target=str(target) if target else None,
                maxQty=qty,
                sector=meta["sector"],
                tick=str(tick),
                fee=str(fee),
            )
        )
    return ranked


def view(row):
    return dict(
        id=row.id,
        session=str(row.session),
        state=row.state,
        revoked=row.revoked,
        canonical=canonical(row.body).decode(),
        digest=digest(row.body),
        result=row.result,
    )


async def scoped(db, user, desk, ident, lock=False):
    paper_scope(user.scope)
    q = select(RankedOpening).where(
        RankedOpening.id == ident,
        RankedOpening.scope == user.scope,
        RankedOpening.account_id == desk,
    )
    r = await db.scalar(q.with_for_update() if lock else q)
    if not r or r.body["owner"] != user.id:
        ts.deny("AUTHORIZATION_NOT_FOUND", 404)
    return r


def server_key():
    from scripts.day_account_producer import private_read

    try:
        key = serialization.load_pem_private_key(
            private_read(Path(settings.MOMENTUM_PAPER_SIGNING_FILE)), password=None
        )
        if (
            not isinstance(key, Ed25519PrivateKey)
            or key.public_key().public_bytes_raw().hex() != settings.MOMENTUM_PAPER_VERIFY_KEY
        ):
            raise ValueError()
        return key
    except (OSError, ValueError, TypeError):
        ts.deny("PAPER_SIGNING_SERVICE_UNAVAILABLE", 503)


async def approve(db, user, desk, ident, hash_, key_id, signature, *, clock=None):
    from app.momentum_worker import RELEASES

    row = await scoped(db, user, desk, ident, True)
    b = row.body
    if b.get("profile") != PROFILE:
        ts.deny("RANKED_APPROVAL_NOT_CURRENT")
    now = (clock or (lambda: datetime.now(UTC)))()
    if (
        row.approval
        or row.revoked
        or digest(b) != hash_
        or now >= datetime.fromisoformat(b["approvalDeadline"])
    ):
        ts.deny("RANKED_APPROVAL_NOT_CURRENT")
    a = await db.get(StrategyActivation, b["activation"])
    acct = await db.get(Account, desk)
    if (
        not a
        or not a.active
        or a.scope != user.scope
        or a.actor != user.id
        or a.revision != b["revision"]
        or a.version != VERSION
        or a.account_id != desk
        or not acct
        or acct.broker_account_ref != b["account"]
        or acct.disconnected_at
        or RELEASES.get((user.scope, b["account"], b["groupMode"])) != b["release"]
    ):
        ts.deny("OPENING_SOURCE_OR_RELEASE_CHANGED")
    mode = b["groupMode"]
    if mode in {EXISTING_BRACKET, cert.EXECUTION}:
        if mode == EXISTING_BRACKET:
            await require_frozen_preparation(db)
        md = await db.scalar(
            select(Mandate)
            .where(Mandate.scope == user.scope)
            .order_by(Mandate.revision.desc())
            .limit(1)
            .with_for_update()
        )
        if (
            not existing_bracket_mandate(md, user.id, desk, b["account"], mode, now)
            or md.revision != b["mandateRevision"]
            or digest(md.desk_terms) != b["mandateDigest"]
            or b.get("execution") != mode
            or b.get("procedureTerms") != existing_bracket_terms(mode)
            or b.get("riskCertification")
            != md.desk_terms["momentumOpeningProcedure"].get("riskCertification")
            or not b.get("release")
            or acct.provider != "ALPACA"
            or acct.method != "BROKER_READ"
            or acct.sync_status != "SYNCED"
        ):
            ts.deny("EXISTING_BRACKET_PREREQUISITES_CHANGED")
    raw = canonical(b)
    await ts.verify_signer(db, user.id, user.scope, key_id, signature, raw)
    enrolled = await db.get(EnrolledSigner, key_id)
    if enrolled.public_key_hex.lower() == settings.MOMENTUM_PAPER_VERIFY_KEY.lower():
        ts.deny("DISTINCT_PAPER_SIGNER_REQUIRED")
    row.approval = dict(
        ownerKey=key_id, ownerSignature=signature, serverSignature=server_key().sign(raw).hex()
    )
    if (clock or (lambda: datetime.now(UTC)))() >= datetime.fromisoformat(b["approvalDeadline"]):
        ts.deny("RANKED_APPROVAL_NOT_CURRENT")
    row.state = "PREPARED_ONLY" if b["groupMode"] == EXISTING_BRACKET else "SIGNED"
    await db.flush()
    return view(row)


async def valid(db, g, now, *, entry):
    from app.momentum_worker import RELEASES

    b = g.body
    # Preparation only. Even valid fixture signatures and a release pin do not
    # enable 09:45 allocation or any managed write for this profile.
    executing = b.get("groupMode") == cert.EXECUTION
    if cert.STANDING in (b.get("groupMode"), b.get("execution")):
        return False
    if EXISTING_BRACKET in (b.get("groupMode"), b.get("execution")) or (
        "procedureTerms" in b and not executing
    ):
        return False
    if executing:
        md = await db.scalar(
            select(Mandate)
            .where(Mandate.scope == g.scope)
            .order_by(Mandate.revision.desc())
            .limit(1)
            .with_for_update(read=True)
        )
        if (
            not existing_bracket_mandate(
                md, b["owner"], g.account_id, b["account"], cert.EXECUTION, now
            )
            or b.get("riskCertification")
            != md.desk_terms["momentumOpeningProcedure"]["riskCertification"]
            or b.get("procedureTerms") != existing_bracket_terms(cert.EXECUTION)
            or b["mandateRevision"] != md.revision
            or b["mandateDigest"] != digest(md.desk_terms)
        ):
            return False
    if settings.INSTALLATION_ID.startswith("momentum-native-"):
        from app.models.native_ledger import NativeOpening
        from app.services.native_equity import binding

        baseline = await db.get(NativeOpening, binding())
        if (
            not baseline
            or baseline.scope != g.scope
            or baseline.desk != g.account_id
            or b["account"] != baseline.native
            or b["groupMode"] != "NATIVE_BRACKET_V1"
        ):
            return False
    signature = g.approval
    if (
        not signature
        or g.revoked
        or settings.TRADING_MODE != "PAPER"
        or settings.ENVIRONMENT not in {"test", "paper"}
    ):
        return False
    a = await db.get(StrategyActivation, b["activation"])
    acct = await db.get(Account, g.account_id)
    if (
        not a
        or not a.active
        or a.mode != "PAPER"
        or a.scope != g.scope
        or a.account_id != g.account_id
        or a.revision != b["revision"]
        or a.version != VERSION
        or a.actor != b["owner"]
        or b["owner"] != settings.OWNER_SUBJECT
        or b["scope"] != settings.gate_scope
        or g.scope != b["scope"]
        or b["mode"] != "PAPER"
        or b["environment"] != settings.ENVIRONMENT
        or b["profile"] != PROFILE
        or b["config"] != sha256(m.CONFIG).hexdigest()
        or b["strategy"] != m.ID
        or b["version"] != m.VERSION
        or b["execution"] != (cert.EXECUTION if executing else m.EXECUTION_PROFILE)
        or b["revocationId"] != g.id
        or not acct
        or acct.scope != g.scope
        or acct.provider != "ALPACA"
        or acct.method != "BROKER_READ"
        or acct.disconnected_at
        or acct.broker_account_ref != b["account"]
        or acct.sync_status != "SYNCED"
        or RELEASES.get((g.scope, b["account"], b["groupMode"])) != b["release"]
        or not b["release"]
    ):
        return False
    if entry and not datetime.fromisoformat(b["open"]) <= now < datetime.fromisoformat(b["cancel"]):
        return False
    if now >= datetime.fromisoformat(b["managementUntil"]):
        return False
    raw = canonical(b)
    try:
        Ed25519PublicKey.from_public_bytes(
            bytes.fromhex(settings.MOMENTUM_PAPER_VERIFY_KEY)
        ).verify(bytes.fromhex(signature["serverSignature"]), raw)
        await ts.verify_signer(
            db, b["owner"], g.scope, signature["ownerKey"], signature["ownerSignature"], raw
        )
    except (ValueError, InvalidSignature, TypeError, KeyError, HTTPException):
        return False
    return True


async def permitted_plan(db, row, kind, now):
    """Execution boundary: reconstruct limits and lineage from the signed grant, not UI state."""
    p = row.terms["plan"]
    ident = row.terms.get("grant")
    g = await db.get(RankedOpening, ident, with_for_update=True)
    if not g or g.state != "ALLOCATED" or not await valid(db, g, now, entry=kind == "ENTRY"):
        return False
    b = g.body
    if (
        p.get("authorizationId") != ident
        or p["authorizationDigest"] != digest(b)
        or row.scope != b["scope"]
        or row.account_id != g.account_id
        or p["quoteFeed"] != "iex"
        or p["otherReservedUsd"] != "0"
        or p["account"] != b["account"]
        or p["desk"] != g.account_id
        or p["activation"] != b["activation"]
        or p["revision"] != b["revision"]
        or p["run"] != b["run"]
        or p["release"] != b["release"]
        or p["resizeSeconds"] != b["resizeSeconds"]
        or p["groupMode"] != b["groupMode"]
        or p.get("riskCertification") != b.get("riskCertification")
        or p["approvedFrom"] != b["open"]
        or p["entryAt"] != b["open"]
        or p["cancelAt"] != b["cancel"]
        or datetime.fromisoformat(p["entryDeadline"])
        > datetime.fromisoformat(b["open"]) + timedelta(minutes=1)
        or p["expires"] != b["managementUntil"]
        or p["session15"]
        != datetime.fromisoformat(b["managementUntil"]).astimezone(m.ET).date().isoformat()
        or kind not in {"ENTRY", "OCO", "CANCEL_PARENT", "CANCEL_GROUP", "CLOSE"}
    ):
        return False
    candidates = (
        await db.scalars(
            select(Position).where(
                Position.scope == g.scope,
                Position.account_id == g.account_id,
                Position.terms["grant"].as_string() == g.id,
            )
        )
    ).all()
    cap = Limits.model_validate(b["limits"])
    capital = risk = D(0)
    sectors = {}
    used = set()
    book = g.result["openingBook"]
    equity = D(book["equity"])
    occupied = set(book["occupiedAssets"])
    from app.models.momentum_worker import MomentumWrite

    for x in candidates:
        if x.id == row.id and x.terms != row.terms:
            return False
        t = x.terms["plan"]
        rank = t["rank"]
        if type(rank) is not int or not 0 < rank <= len(b["ranked"]) or rank in used:
            return False
        used.add(rank)
        r = b["ranked"][rank - 1]
        n = t["units"]
        if (
            x.id != digest([g.scope, g.account_id, VERSION, r["signalId"]])
            or (
                b["groupMode"] == cert.EXECUTION
                and digest(t) != g.result["decisions"][rank - 1].get("planDigest")
            )
            or t["id"] != x.id
            or (
                t["signal"],
                t["asset"],
                t["symbol"],
                t["limit"],
                t["stop"],
                t["target"],
                t["tick"],
                t["feeBoundUsd"],
            )
            != (
                r["signalId"],
                r["asset"],
                r["symbol"],
                r["limit"],
                r["stop"],
                r["target"],
                r["tick"],
                r["fee"],
            )
            or type(n) is not int
            or not 0 < n <= min(r["maxQty"], g.result["decisions"][rank - 1]["units"])
            or t["openingEquity"] != book["equity"]
            or t["asset"] in occupied
        ):
            return False
        v = n * D(r["limit"])
        cost = v + D(r["fee"])
        loss = n * (D(r["limit"]) - D(r["stop"]))
        if (
            cost > cap.maxOrderUsd
            or loss > min(cap.maxOrderRiskUsd, equity * D(".005"))
            or v > equity * D(".20")
        ):
            return False
        capital += cost
        risk += loss
        s = r["sector"]
        sectors[s] = sectors.get(s, D(book["sectorExposure"][s])) + v
        if kind == "ENTRY" and rank < p["rank"] and x.state not in {"ENTRY_SKIPPED", "CLOSED"}:
            if not await db.scalar(
                select(MomentumWrite.id).where(
                    MomentumWrite.position_id == x.id,
                    MomentumWrite.command["kind"].as_string() == "ENTRY",
                )
            ):
                return False
    if (
        len(used) + len(occupied) > cap.maxPositions
        or capital > min(cap.totalUsd, D(book["availableSettledCash"]))
        or risk + D(book["openStopRisk"]) > min(cap.totalRiskUsd, D(".02") * equity)
        or any(n > equity * cap.maxSectorFraction for n in sectors.values())
    ):
        return False
    if kind != "ENTRY" and not await db.scalar(
        select(MomentumWrite.id).where(
            MomentumWrite.position_id == row.id,
            MomentumWrite.command["kind"].as_string() == "ENTRY",
        )
    ):
        return False
    if kind == "ENTRY":
        from app.models.risk import Reservation, RiskSnapshot

        md = await db.scalar(
            select(Mandate)
            .where(Mandate.scope == g.scope)
            .order_by(Mandate.revision.desc())
            .limit(1)
        )
        rr = await db.scalar(
            select(RiskSnapshot)
            .where(RiskSnapshot.scope == g.scope, RiskSnapshot.funded_account_id == g.account_id)
            .order_by(RiskSnapshot.as_of_utc.desc(), RiskSnapshot.id.desc())
            .limit(1)
        )
        if (
            not md
            or md.revision != b["mandateRevision"]
            or digest(md.desk_terms) != b["mandateDigest"]
            or D(p["cashReserveUsd"]) != D(md.desk_terms["cashReserveUsd"])
            or set(p["occupiedAssets"]) != occupied
            or not rr
            or not now - timedelta(seconds=60) <= rr.as_of_utc <= now
            or not rr.momentum_marks
            or (
                b["groupMode"] == cert.EXECUTION
                and rr.momentum_marks.get("equityCertificationRef") != b["riskCertification"]
            )
            or digest([rr.id, rr.momentum_marks]) != g.result["riskDigest"]
            or await db.scalar(
                select(Reservation.id)
                .where(
                    Reservation.scope == g.scope,
                    Reservation.account_id == g.account_id,
                    Reservation.status == "ACTIVE",
                )
                .limit(1)
            )
        ):
            return False
    return p["rank"] in used
