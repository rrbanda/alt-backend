"""AR-004: join a reviewed paper-account ledger to fresh, broker-bound observations.

An enrollment pins an independent accounting source's PUBLIC key and scope.
No HTTP enrollment/writer. No enrolled production source in this build.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from hashlib import sha256

import rfc8785
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from app.brokers import alpaca_paper as paper
from app.config import settings
from app.services import household_funding as household
from app.services.funding_evidence import Movement, cash_tieout
from app.services.paper_balance import check_concentration


@dataclass(frozen=True)
class Enrollment:
    scope: str
    broker_account: str
    desk_account: str
    public_key: str
    review_ref: str
    expires: datetime
    risk_policy_digest: str
    socket_path: str | None = None


# Changes require independent review of source ownership and accounting semantics.
ENROLLED: dict[tuple[str, str], Enrollment] = {}


async def observe(bound=None):
    start = datetime.now(UTC)
    a = await paper.read("/account")
    ref = paper.check_identity(a, bound)
    positions = await paper.read("/positions", shape=list)
    orders = await paper.read("/orders", dict(status="open", limit=500, nested="true"), shape=list)
    b = await paper.read("/account")
    paper.check_identity(b, ref)
    end = datetime.now(UTC)
    if (
        len(orders) >= 500
        or start > end
        or end - start > timedelta(seconds=10)
        or any(
            a.get(k) != b.get(k)
            for k in (
                "cash",
                "currency",
                "status",
                "trading_blocked",
                "account_blocked",
                "trade_suspended_by_user",
            )
        )
        or a["currency"] != "USD"
    ):
        raise ValueError("ACCOUNT_SAMPLE_INCOMPLETE_OR_CHANGED")
    return dict(account=b, positions=positions, orders=orders, native=ref, start=start, end=end)


def verified(packet, obs, scope, desk, asset, now):
    """Produce typed, attributed inputs only. A valid signature is not trading authority."""
    en = ENROLLED.get((scope, desk))
    if (
        not en
        or (scope, desk, obs["native"]) != (en.scope, en.desk_account, en.broker_account)
        or not en.review_ref
        or now >= en.expires
    ):
        raise ValueError("ACCOUNTING_SOURCE_NOT_ENROLLED")
    body = packet["body"]
    raw = rfc8785.dumps(body)
    if en.public_key.casefold() in {
        settings.STRATEGY_GRANT_PUBLIC_KEY.casefold(),
        settings.PAPER_DAY_REVIEW_PUBLIC_KEY.casefold(),
    }:
        raise ValueError("INDEPENDENT_ACCOUNTING_KEY_REQUIRED")
    Ed25519PublicKey.from_public_bytes(bytes.fromhex(en.public_key)).verify(
        bytes.fromhex(packet["signature"]), raw
    )
    if any(
        body.get(k) != v
        for k, v in dict(
            profile="DAY_ACCOUNT_LEDGER_V1",
            scope=scope,
            deskAccount=desk,
            nativeAccount=obs["native"],
            assetId=asset,
            currency="USD",
        ).items()
    ):
        raise ValueError("ACCOUNTING_BINDING_MISMATCH")
    at = paper.stamp(body["asOf"])
    if not (
        at
        <= obs["start"]
        <= obs["end"]
        <= now
        < min(en.expires, paper.stamp(body["expiresAt"]), at + timedelta(seconds=60))
    ):
        raise ValueError("ACCOUNTING_SOURCE_STALE")
    a = obs["account"]
    if a.get("status") != "ACTIVE" or any(
        a.get(k) is not False
        for k in ("trading_blocked", "account_blocked", "trade_suspended_by_user")
    ):
        raise ValueError("ACCOUNT_PERMISSION_UNCONFIRMED")
    check_concentration(a, obs["positions"])
    # v1 does not certify classification/fees/heat for pending external orders.
    if obs["orders"]:
        raise ValueError("OUTSTANDING_ORDERS_REQUIRE_RECONCILIATION")
    if any(p["asset_id"] == asset for p in obs["positions"]):
        raise ValueError("DAY_EXISTING_TARGET_POSITION")

    def amount(x, signed=False):
        return D(paper.amount(x, signed=signed))

    # Match each signed line against native identity, quantity and valuation.
    lines = body["positions"]
    by_asset = {r["assetId"]: r for r in lines}
    if (
        len(by_asset) != len(lines)
        or len(lines) != len(obs["positions"])
        or set(by_asset) != {p["asset_id"] for p in obs["positions"]}
    ):
        raise ValueError("ACCOUNT_POSITIONS_MISMATCH")
    holdings = []
    for p in obs["positions"]:
        r = by_asset[p["asset_id"]]
        if (
            p["side"] != "long"
            or amount(p["qty"]) != amount(r["qty"])
            or amount(p["market_value"]) != amount(r["grossUsd"])
            or not all(
                isinstance(r[k], str) and r[k].strip() for k in ("sector", "sectorRef", "heatRef")
            )
        ):
            raise ValueError("ACCOUNT_POSITION_LINE_MISMATCH")
        holdings.append(
            household.Line(r["assetId"], r["sector"], amount(r["grossUsd"]), amount(r["heatUsd"]))
        )
    if not all(
        isinstance(body.get(k), str) and body[k].strip()
        for k in (
            "openingRef",
            "coverageRef",
            "sector",
            "sectorRef",
            "feeRef",
            "bookRef",
            "snapshotId",
        )
    ):
        raise ValueError("ACCOUNT_SOURCE_REFERENCE_REQUIRED")
    cash = amount(a["cash"])
    equity = amount(a["equity"])
    fee = amount(body["maxFeeUsd"])
    if cash != amount(body["cashUsd"]) or equity != amount(body["equityUsd"]) or fee <= 0:
        raise ValueError("ACCOUNT_CASH_EQUITY_OR_FEE_MISMATCH")
    moves = tuple(
        Movement(
            m["deskAccount"],
            m["ref"],
            paper.stamp(m["bookedAt"]),
            paper.stamp(m["settledAt"]) if m["settledAt"] else None,
            amount(m["usd"], signed=True),
        )
        for m in body["movements"]
    )
    proof = household.CashProof(
        desk,
        amount(body["openingUsd"]),
        paper.stamp(body["openingAt"]),
        body["openingRef"],
        body["coverageRef"],
        moves,
        body["coverageComplete"],
        body["openingFullySettled"],
    )
    cash_tieout(
        account=desk,
        opening=proof.opening,
        baseline_at=proof.at,
        observed_at=at,
        observed_cash=cash,
        movements=moves,
        baseline_ref=proof.baseline_ref,
        coverage_ref=proof.coverage_ref,
        all_movements_reconciled=proof.complete,
        no_opening_unsettled=proof.opening_fully_settled,
    )
    book = household.Book(
        desk, body["snapshotId"], body["bookRef"], at, equity, cash, tuple(holdings), (), True
    )
    return (
        book,
        proof,
        dict(
            accountEvidenceDigest=sha256(raw).hexdigest(),
            accountingReviewRef=en.review_ref,
            sector=body["sector"],
            sectorRef=body["sectorRef"],
            feeUsd=str(fee),
            feeRef=body["feeRef"],
        ),
    )


async def stage(db, user, account_id, run_id, sid, packet, obs):
    """Private preflight producer; caller commits. Never reserves or submits.

    Initial source supports a reconciled single-account household and no open
    orders. Other household members require their own verified book sources.
    """
    from sqlalchemy import select
    from app.models.account import Account
    from app.models.day_review import DayPreflight
    from app.models.risk import RiskSnapshot
    from app.models.strategy import Signal, StrategyActivation, ScanRun, Strategy
    from app.research import day_breakout
    from app.research.decisions import digest
    from app.services import activations, sec_qualification, strategy_agent

    if (
        settings.ENVIRONMENT not in {"test", "paper"}
        or settings.TRADING_MODE != "PAPER"
        or user.scope != settings.gate_scope
    ):
        raise ValueError("PAPER_SOURCE_REQUIRED")
    act = await db.scalar(
        select(StrategyActivation)
        .where(
            StrategyActivation.scope == user.scope,
            StrategyActivation.account_id == account_id,
            StrategyActivation.actor == user.id,
            StrategyActivation.mode == "PAPER",
            StrategyActivation.active.is_(True),
            StrategyActivation.version == day_breakout.VERSION,
        )
        .with_for_update()
    )
    now = datetime.now(UTC)
    if (
        not act
        or activations.grant_state(act, now) != "QUALIFICATION_REQUIRED"
        or act.requested_limits.get("entryApproval") not in {"OWNER_REVIEW", "DAY_SESSION_AUTO_V1"}
        or act.requested_limits.get("timedExitPolicy")
        or act.requested_limits.get("protectionPolicy") != "POST_FILL_GTC_V1"
    ):
        raise ValueError("DAY_OWNER_REVIEW_REQUIRED")
    release = await sec_qualification.require(db, user.scope, act.version)
    run = await db.scalar(strategy_agent.run_query(act).limit(1))
    h = (
        ((run.baseline.get("rulesHandoffs") or {}).get(sid) or {}).get("terms")
        if run and run.id == run_id
        else None
    )
    if not h or now >= paper.stamp(h["entryExpiresAt"]):
        raise ValueError("CURRENT_PUBLISHED_HANDOFF_REQUIRED")
    acct = await db.get(Account, account_id)
    paper.assert_binding(acct)
    if acct.scope != user.scope or acct.broker_account_ref != obs["native"]:
        raise ValueError("ACCOUNT_BINDING_CHANGED")
    from app.services import paper_balance

    if (act.requested_limits or {}).get("fundingBasis") == paper_balance.DAY_POLICY:
        if packet is not None:
            raise ValueError("UNEXPECTED_ACCOUNTING_PACKET")
        from app.services.day_broker_balance import native_inputs

        book, risk, fields, policy, expires = await native_inputs(db, acct, h, obs, now)
    else:
        book, risk, fields, policy, expires = await ledger_inputs(
            db, user, account_id, run, sid, h, packet, obs, now
        )
    return await freeze_preflight(
        db, user, act, run, sid, h, book, risk, fields, policy, expires, release, obs, now
    )


async def ledger_inputs(db, user, account_id, run, sid, h, packet, obs, now):
    from app.research.decisions import digest

    book, proof, fields = verified(packet, obs, user.scope, account_id, h["instrumentId"], now)
    v = packet["body"]
    if (v.get("runId"), v.get("signalId"), v.get("termsDigest")) != (run.id, sid, h["termsDigest"]):
        raise ValueError("ACCOUNTING_SIGNAL_BINDING_MISMATCH")
    policy = v["riskPolicy"]
    if digest(policy) != ENROLLED[user.scope, account_id].risk_policy_digest:
        raise ValueError("RISK_POLICY_CHANGED")
    risk = await household.prepare_snapshot(
        db,
        user,
        account_id=account_id,
        mandate_id=policy["mandateId"],
        books=[book],
        cash_proof=proof,
        policy_ref=digest(policy),
        risk_fraction=D(policy["riskFraction"]),
        sector_caps={k: D(n) for k, n in policy["sectorCaps"].items()},
        heat_cap=D(policy["heatCap"]),
    )
    return (
        book,
        risk,
        fields,
        policy,
        min(
            ENROLLED[user.scope, account_id].expires,
            paper.stamp(v["expiresAt"]),
            book.at + timedelta(seconds=60),
        ),
    )


async def freeze_preflight(
    db, user, act, run, sid, h, book, risk, fields, policy, expires, release, obs, now
):
    from sqlalchemy import select
    from app.models.day_review import DayPreflight
    from app.models.risk import RiskSnapshot
    from app.models.strategy import Signal, ScanRun, Strategy
    from app.research.decisions import digest

    run_id, account_id = run.id, act.account_id
    # Materialize a qualified research signal from the original frozen terms.
    # A rules-only breakout has no earnings-surprise (SUE) measurement.
    strategies = (
        await db.scalars(
            select(Strategy).where(
                Strategy.version == act.version, Strategy.status == "PAPER_ELIGIBLE"
            )
        )
    ).all()
    if len(strategies) != 1:
        raise ValueError("QUALIFIED_STRATEGY_RECORD_REQUIRED")
    if not await db.get(ScanRun, run.id):
        db.add(
            ScanRun(
                id=run.id,
                strategy_id=strategies[0].id,
                scope=user.scope,
                status="COMPLETED",
                started_at=paper.stamp(run.baseline["asOf"]),
                completed_at=paper.stamp(run.baseline["baselineDecisionAt"]),
                candidate_count=sum(i["state"] == "CONFIRMED" for i in run.baseline["items"]),
                stale=False,
            )
        )
        await db.flush()
    if not await db.get(Signal, sid):
        db.add(
            Signal(
                id=sid,
                scan_run_id=run.id,
                instrument_id=h["instrumentId"],
                display_ticker=h["symbol"],
                sue=None,
                entry_reference_price=D(h["limitUsd"]),
                proposed_bound=D(h["limitUsd"]),
                stop_price=D(h["stopUsd"]),
                session_window=h["profile"],
                eligibility_status="ELIGIBLE",
            )
        )
        await db.flush()
    signal = (
        await db.execute(
            select(Signal, ScanRun, Strategy)
            .join(ScanRun, ScanRun.id == Signal.scan_run_id)
            .join(Strategy, Strategy.id == ScanRun.strategy_id)
            .where(
                Signal.id == sid,
                ScanRun.id == run_id,
                ScanRun.scope == user.scope,
                ScanRun.status == "COMPLETED",
                ScanRun.stale.is_(False),
                Strategy.version == act.version,
                Strategy.status == "PAPER_ELIGIBLE",
                Signal.eligibility_status == "ELIGIBLE",
                Signal.instrument_id == h["instrumentId"],
                Signal.display_ticker == h["symbol"],
                Signal.stop_price == D(h["stopUsd"]),
                Signal.proposed_bound == D(h["limitUsd"]),
            )
        )
    ).one_or_none()
    if not signal:
        raise ValueError("QUALIFIED_NORMALIZED_SIGNAL_REQUIRED")
    items = [i for i in run.baseline["items"] if i.get("signalId") == sid]
    if len(items) != 1 or items[0]["state"] != "CONFIRMED":
        raise ValueError("PUBLISHED_SIGNAL_CONFLICT")
    q = items[0]["evidence"]
    quote_at = paper.stamp(q["quoteAt"])
    if (
        not book.at <= quote_at <= now < quote_at + timedelta(seconds=10)
        or fields["sector"] not in policy["sectorCaps"]
    ):
        raise ValueError("PREFLIGHT_TIMING_OR_SECTOR_UNKNOWN")
    candidate = dict(
        **fields,
        scope=user.scope,
        accountId=account_id,
        assetId=h["instrumentId"],
        revision=act.revision,
        grantDigest=act.signed_grant["digest"],
        termsDigest=h["termsDigest"],
        qualificationDigest=release.report_digest,
        observedAt=book.at.isoformat(),
        quoteAt=quote_at.isoformat(),
        feed="iex",
        quoteRef=h["sourceDigest"],
        bid=q["bid"],
        ask=q["ask"],
        fundingRef=digest(fields["paperFunding"])
        if "paperFunding" in fields
        else risk.funding_evidence_ref,
        equityUsd=str(book.equity),
        positionRef=digest(
            [
                obs["native"],
                obs["end"].isoformat(),
                [(p["asset_id"], str(p["qty"]), str(p["market_value"])) for p in obs["positions"]],
            ]
        ),
        accountingExpiresAt=expires.isoformat(),
        positions=[
            dict(asset_id=p["asset_id"], market_value=str(p["market_value"]))
            for p in obs["positions"]
        ],
        openTargetOrders=[],
    )
    old = await db.get(DayPreflight, (run_id, sid))
    if old:
        if old.risk_id != risk.id or old.terms != candidate:
            raise ValueError("DAY_PREFLIGHT_ALREADY_FROZEN")
        return old
    if not await db.get(RiskSnapshot, risk.id):
        db.add(risk)
        await db.flush()
    if datetime.now(UTC) >= min(paper.stamp(h["entryExpiresAt"]), expires, release.expires_at):
        raise ValueError("PREFLIGHT_EXPIRED")
    result = DayPreflight(run_id=run_id, sid=sid, risk_id=risk.id, terms=candidate)
    db.add(result)
    await db.flush()
    return result
