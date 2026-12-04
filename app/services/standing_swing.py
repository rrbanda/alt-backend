"""AR-001/002/003/004. Standing swing worker; a new grant never recreates a sleeve."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import httpx
from sqlalchemy import select, text

from app.brokers import alpaca_paper as paper
from app.config import settings
from app.database import async_session_factory
from app.models.account import Account
from app.models.mandate import Mandate
from app.models.momentum_worker import MomentumRunPosition as Position
from app.models.momentum_worker import MomentumWrite as Write
from app.models.ranked_opening import RankedOpening
from app.models.risk import RiskSnapshot
from app.models.strategy import ActivationRun, DeskScan, StrategyActivation
from app.research import alt_mom as m
from app.research import entry_timing as timing
from app.research.decisions import digest
from app.services import auto_ranked_pilot as pilot
from app.services import free_paper
from app.services import momentum_morning as morning
from app.services import ranked_opening as ranked
from app.services import standing_grant as grant
from app.services import strategy_catalog as catalog
from app.services.validation_book import account_sample

MARK = "STANDING_SHARED_SLEEVE_V1"
FENCE = text("select pg_advisory_xact_lock(hashtextextended('pv-submit:'||:s,0))")


def worker_binding(native):
    if (
        not settings.MOMENTUM_STANDING_PAPER
        or not settings.MOMENTUM_VALIDATION_WORKER
        or settings.MOMENTUM_PAPER_AUTO
        or settings.POSTFILL_PAPER_ENABLED
        or settings.PAPER_AUTO_APPROVE
        or settings.BOT_MODE != "PAPER"
        or settings.TRADING_MODE != "PAPER"
        or settings.ENVIRONMENT != "paper"
        or settings.INSTALLATION_ID != "local-strategy-shadow"
        or settings.ALPACA_BASE_URL.rstrip("/") != paper.PAPER
        or not native
        or not settings.OWNER_SUBJECT
        or native != settings.MOMENTUM_VALIDATION_ACCOUNT_ID
    ):
        raise ValueError("STANDING_SWING_WORKER_REQUIRED")


async def authority(db, desk, native, now, *, origin=None, entry=True):
    worker_binding(native)
    s = settings.gate_scope
    g = await grant.active(
        db, s, desk, native, now, **({} if entry else dict(for_entry=False, grant_id=origin))
    )
    policy = g["policy"]
    if entry and (
        settings.PAPER_RANKED_PILOT_WORKER != (policy.get("pilotPolicy") == pilot.POLICY)
    ):
        raise ValueError("RANKED_PILOT_WORKER_SCOPE_CHANGED")
    account = await db.get(Account, desk)
    _exec = catalog.execution_registry().get(policy.get("version"))
    if (
        not account
        or account.sync_status != "SYNCED"
        or policy["strategyEnabled"] is not True
        or not _exec
        or policy.get("swingProcedure") != _exec["bracket_profile"]
        or policy["scope"] != s
        or policy["desk"] != desk
        or policy["account"] != native
        or origin
        and origin != g["id"]
    ):
        raise ValueError("ORIGINATING_SWING_GRANT_REQUIRED")
    _exec_reg = catalog.execution_registry().get(policy.get("version"), {})
    proof_required = bool(_exec_reg.get("proof_mechanism"))
    free = policy.get("riskPolicy") == free_paper.VERSION
    ref = None
    if entry and policy.get("legacyCommissioning"):
        ref = digest(policy["legacyCommissioning"])
    elif entry and policy.get("pilotPolicy") == pilot.POLICY:
        row = await pilot.terminal(db, s, desk, native)
        ref = pilot.receipt(row)
    elif entry and proof_required:
        ref = await grant.require_validation(
            db,
            s,
            desk,
            native,
            **({"free": True} if free else {}),
            **({"at_open": True} if timing.fields(policy) else {}),
        )
    if entry and proof_required and (not isinstance(ref, str) or len(ref) != 64):
        raise ValueError("MECHANICAL_RECEIPT_REQUIRED")
    return g, ref


async def sources(db, desk, now, free=False):
    scope = settings.gate_scope
    a = await db.scalar(
        select(StrategyActivation).where(
            StrategyActivation.scope == scope,
            StrategyActivation.account_id == desk,
            StrategyActivation.actor == settings.OWNER_SUBJECT,
            StrategyActivation.mode == "PAPER",
            StrategyActivation.active.is_(True),
            StrategyActivation.version.in_(list(catalog.execution_registry())),
        )
    )
    if not a:
        raise ValueError("ACTIVE_REGISTERED_STRATEGY_REQUIRED")
    today = now.astimezone(m.ET).date()
    prior = max(d for d in m.schedule(today - timedelta(days=12), today) if d < today)
    run = await db.scalar(
        select(ActivationRun).where(
            ActivationRun.activation_id == a.id,
            ActivationRun.session == prior,
            ActivationRun.version == a.version,
            ActivationRun.revision == a.revision,
        )
    )
    scan = await db.get(DeskScan, run.scan_id) if run and run.scan_id else None
    if (
        not scan
        or scan.scope != scope
        or scan.mode != "PAPER"
        or scan.session != prior
        or scan.result.get("strategyVersion") not in catalog.execution_registry()
        or scan.result.get("coverage") not in (("COMPLETE", "PARTIAL") if free else ("COMPLETE",))
        or scan.result.get("status") != "COMPLETE"
        or max(run.observed, scan.created) > now
    ):
        raise ValueError("COMPLETE_PUBLISHED_PRIOR_SESSION_REQUIRED")
    md = await db.scalar(
        select(Mandate)
        .where(Mandate.scope == scope + (":standing-free-v2" if free else ":standing-sleeve"))
        .order_by(Mandate.revision.desc())
        .limit(1)
    )
    if (
        not md
        or md.confirmed_by != settings.OWNER_SUBJECT
        or not md.confirmed_at
        or md.confirmed_at > now
        or desk not in md.desk_terms.get("accountIds", [])
        or md.desk_terms.get("instrumentTermsPolicy")
        != (free_paper.VERSION if free else grant.DESK_TERMS["instrumentTermsPolicy"])
        or D(md.desk_terms["cashReserveUsd"]) != 0
    ):
        raise ValueError("CONFIRMED_INSTRUMENT_AND_RESERVE_TERMS_REQUIRED")
    return a, run, scan, md


def compile_rank(batch, published, md, policy, now, evidence, *, scan_fn=None):
    from types import SimpleNamespace

    scan = (scan_fn or m.scan)(batch)
    local = now.astimezone(m.ET)
    if (
        scan["entrySession"] != str(local.date())
        or not timing.due(local, policy)
        or [(r["signalId"], r["assetId"], r["ticker"]) for r in scan["ranked"]]
        != [(r["signalId"], r["instrumentId"], r["symbol"]) for r in published.selections]
        or any(
            published.evidence[r["signalId"]]["snapshotId"] != scan["sourceDigest"]
            for r in scan["ranked"]
        )
    ):
        raise ValueError("STANDING_RANK_OR_SESSION_CHANGED")
    v = policy["limits"]
    caps = ranked.Limits(
        maxOrderUsd=v["positionNotional"],
        maxOrderRiskUsd=v["riskPerTrade"],
        totalUsd=v["allocation"],
        totalRiskUsd=v["aggregateRisk"],
        maxPositions=v["slots"],
        maxSectorFraction=v["sectorFraction"],
        maxShares=policy["pilotLimits"]["maxShares"]
        if policy.get("automation") == pilot.VERSION
        else 10000000,
    )
    rows = []
    for rank, r in enumerate(scan["ranked"], start=1):
        meta = evidence.get(r["assetId"], {"skip": "INSTRUMENT_TERMS_MISSING"})
        if "skip" not in meta and paper.stamp(meta["validUntil"]) > now:
            from decimal import ROUND_FLOOR

            from app.services.instrument_underwriting import priced_terms

            tick = D(meta["tickUsd"])
            lim = (D(r["measurements"]["close"]) * D("1.005") / tick).to_integral_value(
                rounding=ROUND_FLOOR
            ) * tick
            maximum = min(caps.maxShares, int(D(v["positionNotional"]) / lim)) if lim > 0 else 0
            try:
                meta = priced_terms(meta, lim, maximum)
            except ValueError as exc:
                meta = {"skip": str(exc)}
        if "skip" in meta or paper.stamp(meta["validUntil"]) <= now:
            rows.append(
                dict(
                    rank=rank,
                    signalId=r["signalId"],
                    asset=r["assetId"],
                    symbol=r["ticker"],
                    maxQty=0,
                    termsSkip=meta.get("skip", "INSTRUMENT_TERMS_EXPIRED"),
                )
            )
            continue
        stub = SimpleNamespace(desk_terms={"dayInstrumentTerms": {r["assetId"]: meta}})
        (candidate,) = ranked.ranked_terms({"ranked": [r]}, stub, caps)
        if policy.get("automation") == pilot.VERSION:
            skip = pilot.size_reason(candidate, policy["pilotLimits"])
            if skip:
                candidate.update(termsSkip=skip, maxQty=0)
        rows.append(candidate | dict(rank=rank, underwriting=meta))
    return dict(
        **timing.fields(policy),
        **(
            {"timingConfigDigest": digest([scan["configDigest"], timing.OPEN])}
            if timing.fields(policy)
            else {}
        ),
        source=scan["sourceDigest"],
        config=scan["configDigest"],
        ranked=rows,
        limits=caps.model_dump(mode="json"),
        open=local.replace(second=0, microsecond=0).isoformat(),
        session15=scan["session15"],
    )


async def fetch_terms(native, selections, now, *, batch=None):
    from app.services.instrument_underwriting import resolve

    sem = asyncio.Semaphore(6)
    eligible = free_paper.directory(batch) if batch else {}

    async def one(r):
        async with sem:
            try:
                meta = (
                    await free_paper.terms(
                        native, r["instrumentId"], r["symbol"], now, eligible, batch.universeRef
                    )
                    if batch
                    else await resolve(native, r["instrumentId"], r["symbol"], now)
                )
            except paper.HTTPException:
                meta = {"skip": "NATIVE_SOURCE_UNAVAILABLE"}
            except ValueError as exc:
                meta = {"skip": str(exc)}
            except (OSError, TimeoutError, httpx.HTTPError, ArithmeticError, KeyError, TypeError):
                meta = {"skip": "UNDERWRITING_SOURCE_UNAVAILABLE"}
        return r["instrumentId"], meta

    if not selections:
        return {}
    tasks = {asyncio.create_task(one(r)): r["instrumentId"] for r in selections}
    try:
        done, pending = await asyncio.wait(tasks, timeout=5)
        return {
            **dict(t.result() for t in done),
            **{tasks[t]: {"skip": "UNDERWRITING_FETCH_DEADLINE"} for t in pending},
        }
    finally:
        for t in tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def risk_mark(db, desk, native, now, receipt):
    """Only the separate, historical sleeve projection qualifies. Never account-equity history."""
    scope = settings.gate_scope
    from app.services.standing_sleeve import baseline as load_baseline

    baseline = await load_baseline(db, desk, native)
    # Dedicated projection namespace: other profiles consume the latest snapshot
    # in their account scope and must never mistake sleeve equity for account equity.
    series = select(RiskSnapshot).where(
        RiskSnapshot.scope == scope + ":standing-sleeve",
        RiskSnapshot.funded_account_id == desk,
        RiskSnapshot.momentum_marks["sourcePolicy"].as_string() == MARK,
    )
    if "riskEpoch" in baseline:
        series = series.where(
            RiskSnapshot.momentum_marks["baselineRef"].as_string() == digest(baseline)
        )
    risk = await db.scalar(
        series.order_by(RiskSnapshot.as_of_utc.desc(), RiskSnapshot.id.desc()).limit(1)
    )
    mark = risk.momentum_marks if risk else {}
    latch_recover = settings.PAPER_LATCH_AUTO_RECOVER
    if (
        not baseline
        or not risk
        or not now - timedelta(seconds=60) <= risk.as_of_utc <= now
        or mark.get("baselineRef") != digest(baseline)
        or mark.get("native") != native
        or mark.get("spyTerminalReceipt", mark.get("mechanicalReceipt")) != receipt
        or mark.get("historyComplete") is not True
        or mark.get("dailyLossPaused") is not False
        or (not latch_recover and mark.get("drawdownLatched") is not False)
        or not mark.get("historyRef")
        or mark.get("blockers") != []
        or D(baseline["allocation"]) != 25000
    ):
        raise ValueError("CURRENT_SHARED_SLEEVE_HISTORY_REQUIRED")
    # Daily loss pause always applies; drawdown pause is config-gated in paper mode.
    pause = m.entry_pause(
        D(mark["equity"]), D(mark["sessionStartEquity"]), D(mark["peakEquity"]), False
    )
    if pause == "DAILY_LOSS_PAUSE" or (not latch_recover and pause):
        raise ValueError("SLEEVE_LOSS_PAUSED")
    # An apparently healthy later snapshot or a renewal cannot erase a recorded
    # pause. Recheck actual historical breaches as well as a producer's latch.
    # When PAPER_LATCH_AUTO_RECOVER is set, historical drawdown latch is skipped;
    # today's daily loss check is always enforced.
    history = (
        await db.scalars(
            series.where(RiskSnapshot.momentum_marks["native"].as_string() == native).order_by(
                RiskSnapshot.as_of_utc, RiskSnapshot.id
            )
        )
    ).all()
    peak = D(baseline.get("carriedPeak", baseline["allocation"]))
    session_starts = {}
    for obs in history:
        v = obs.momentum_marks
        day = obs.as_of_utc.astimezone(m.ET).date()
        equity = D(v["equity"])
        recorded = D(v["peakEquity"])
        start = D(v["sessionStartEquity"])
        if (
            v["baselineRef"] != digest(baseline)
            or recorded < peak
            or session_starts.setdefault(day, start) != start
            or (not latch_recover and v["drawdownLatched"] is not False)
            or (
                not latch_recover
                and m.entry_pause(equity, start, recorded, False)
                == "DRAWDOWN_REAUTHORIZATION_REQUIRED"
            )
            or (
                day == now.astimezone(m.ET).date()
                and (v["dailyLossPaused"] is not False or equity <= start * D(".98"))
            )
        ):
            raise ValueError("SHARED_SLEEVE_HISTORICAL_PAUSE")
        peak = max(peak, recorded)
    return mark, digest([risk.id, mark]), baseline


async def commitments(db, desk, native, mark, now, opening=None):
    # Unknown/foreign commitments cannot be spent. Sleeve positions are covered
    # by the trusted mark's exact state/observation digest (including reservations).
    busy = await db.scalar(
        text("""select exists(
        select 1 from reservations r join accounts a on a.id=r.account_id
          where a.broker_account_ref=:n and r.status='ACTIVE'
        union all select 1 from external_action_slots where native=:n
        union all select 1 from paper_validation_tickets t join accounts a on a.id=t.desk
          where a.broker_account_ref=:n and not exists(select 1 from standing_probes p
          where p.ticket=t.id and p.native=:n) and (t.client_id is not null or
          (not t.revoked and t.expires>:at)))"""),
        dict(n=native, at=now),
    )
    if settings.PAPER_RANKED_PILOT_WORKER and await db.scalar(
        text("""select exists(
        select from validation_once_consents c join validation_once_reviews r using(ref,native)
        where c.native=:n and r.desk=:d and r.scope=:s and r.body->>'image'=:image
        and cast(r.body->>'untilET' as timestamptz)>:t and not exists(
        select from momentum_run_positions p where p.id=c.ref and p.state in ('CLOSED','ENTRY_SKIPPED')))"""),  # noqa: E501
        dict(n=native, d=desk, s=settings.gate_scope, image=settings.PAPER_EXECUTOR_IMAGE, t=now),
    ):
        raise ValueError("SLOT_RESERVED_FOR_OWNER_EXECUTION_VALIDATION")
    positions = (
        await db.scalars(
            select(Position)
            .join(Account, Account.id == Position.account_id)
            .where(Account.broker_account_ref == native)
        )
    ).all()
    previous = []
    held = set()
    _registered_brackets = frozenset(
        v["bracket_profile"] for v in catalog.execution_registry().values()
    )
    for x in positions:
        if opening and x.terms.get("standingOpening") == opening:
            continue
        if x.terms["plan"]["groupMode"] not in _registered_brackets | {
            "OWNER_ONCE_PAPER_BRACKET_VALIDATION_V1"
        }:
            if x.state not in {"CLOSED", "ENTRY_SKIPPED"}:
                raise ValueError("COMPETING_MOMENTUM_POSITION")
            continue
        if (
            x.scope != settings.gate_scope
            or x.account_id != desk
            or x.state
            not in {"CLOSED", "ENTRY_SKIPPED", "PROTECTED", "AUTHORIZED", "ENTRY_WORKING"}
            or (
                x.state == "CLOSED"
                and (x.observation or {}).get("realizedNetUsd") is None
                and x.terms["plan"].get("underwriting", {}).get("feePolicy") != free_paper.VERSION
                and not (
                    x.observation
                    and x.observation.get("filled") == "0"
                    and x.observation.get("executions") == {}
                    and x.observation.get("owned") == 0
                    and x.observation.get("workingIds") == []
                )
            )
        ):
            raise ValueError("SLEEVE_OWNERSHIP_OR_COSTS_UNRESOLVED")
        previous.append([x.id, x.state, x.observation])
        if x.state in {"PROTECTED", "ENTRY_WORKING", "AUTHORIZED"}:
            a = x.terms["plan"]["asset"]
            if a in held or (
                x.state == "PROTECTED"
                and (
                    x.observation.get("owned", 0) <= 0
                    or x.observation["protected"] != x.observation["owned"]
                )
            ):
                raise ValueError("SLEEVE_OWNERSHIP_OR_COSTS_UNRESOLVED")
            held.add(a)
    if (
        busy
        or sorted(held) != sorted(mark["occupiedSleeveAssets"])
        or digest(sorted(previous)) != mark["positionLedgerRef"]
    ):
        raise ValueError("COMPETING_OR_UNRECONCILED_COMMITMENT")


def opening_book(mark, ref, base, snap, reserve, now, native):
    if (
        snap["native"] != native
        or snap["reconciled"] is not True
        or not now - timedelta(seconds=5) <= snap["start"] <= snap["at"] <= now
        or mark["nativeBookRef"] != native_ref(snap)
    ):
        raise ValueError("SLEEVE_ACCOUNT_BOOK_CHANGED")
    equity = min(D("25000"), D(mark["equity"]))
    cash = min(
        equity,
        D(mark["freeSleeveCash"]),
        D(snap["availableCash"]) - reserve - D(mark["reservedAccountCash"]),
    )
    # External holdings veto their names, not a slot, sector or sleeve risk.
    return m.OpeningBook(
        startingEquity=base["allocation"],
        equity=equity,
        priorCloseEquity=equity,
        peakEquity=equity,
        drawdownLatched=False,
        availableSettledCash=max(D(0), cash),
        openStopRisk=mark["openAndReservedRisk"],
        occupiedAssets=tuple(mark["occupiedSleeveAssets"]),
        sectorExposure=mark["sectorExposure"],
        sourceRef=ref,
    )


def native_ref(snap):
    return digest(
        [
            snap[k]
            for k in (
                "native",
                "accountEquity",
                "bookedCash",
                "buyingPower",
                "holdings",
                "orders",
            )
        ]
    )


async def opening(
    desk,
    native,
    *,
    sessions=async_session_factory,
    clock=lambda: datetime.now(UTC),
    sample=account_sample,
    quotes=None,
):
    now = clock()
    local = now.astimezone(m.ET)
    if not timing.possible(now):
        return
    async with sessions() as db:
        g, proof = await authority(db, desk, native, now)
        if not timing.due(now, g["policy"]):
            return
        free = g["policy"].get("riskPolicy") == free_paper.VERSION
        a, run, published, md = await sources(db, desk, now, free)
        if await db.scalar(
            select(RankedOpening.id).where(
                RankedOpening.scope == settings.gate_scope,
                RankedOpening.account_id == desk,
                RankedOpening.session == local.date(),
            )
        ):
            return
        initial_mark, _, _ = await risk_mark(db, desk, native, now, proof)
        batch = catalog.execution_registry()[a.version].get("archive_fn", ranked.archive)(
            published.session, complete=not free
        )
        lineage = (a.id, a.revision, run.id, published.id, md.revision, digest(md.desk_terms))
    wanted = {r["instrumentId"]: r for r in published.selections}
    for asset, prior_terms in initial_mark["occupiedTerms"].items():
        wanted.setdefault(asset, dict(instrumentId=asset, symbol=prior_terms["symbol"]))
    evidence = await fetch_terms(
        native, list(wanted.values()), now, **({"batch": batch} if free else {})
    )
    terms_at = clock()
    _exec_reg = catalog.execution_registry()[a.version]
    _exec_bracket = _exec_reg["bracket_profile"]
    _scan_fn = _exec_reg.get("scan_fn")
    _allocate_fn = _exec_reg.get("allocate_fn")
    b = compile_rank(batch, published, md, g["policy"], terms_at, evidence, scan_fn=_scan_fn)
    qs, quote_skips = [], {}
    if b["ranked"]:
        if quotes is None:
            qs, quote_skips = await morning.opening_observations(b)
        else:
            qs = await quotes(b)
    snap = await sample(native)
    scope = settings.gate_scope
    if g["policy"].get("pilotPolicy") == pilot.POLICY and not snap.get("pilotTerminalRef"):
        snap = await pilot.corroborate(
            sessions,
            scope,
            desk,
            native,
            snap,
            clock,
            hold=g["policy"].get("historicalReservation"),
            legacy=g["policy"].get("legacyCommissioning"),
        )
    async with sessions.begin() as db:
        await db.execute(FENCE, dict(s=scope))
        now = clock()
        g2, proof2 = await authority(db, desk, native, now, origin=g["id"])
        a, run, published, md = await sources(db, desk, now, free)
        if (
            proof2 != proof
            or lineage
            != (a.id, a.revision, run.id, published.id, md.revision, digest(md.desk_terms))
            or b
            != compile_rank(
                batch, published, md, g2["policy"], terms_at, evidence, scan_fn=_scan_fn
            )
        ):
            raise ValueError("OPENING_SOURCE_CHANGED")
        if await db.scalar(
            select(RankedOpening.id).where(
                RankedOpening.scope == scope,
                RankedOpening.account_id == desk,
                RankedOpening.session == local.date(),
            )
        ):
            return
        mark, ref, base = await risk_mark(db, desk, native, now, proof)
        await commitments(db, desk, native, mark, now)
        if g["policy"].get("automation") == pilot.VERSION:
            await pilot.admission(
                db,
                scope,
                desk,
                native,
                now,
                g["policy"]["pilotLimits"],
                snap=snap,
                hold=g["policy"].get("historicalReservation"),
                forward="riskEpochTerms" in g["policy"],
                legacy=g["policy"].get("legacyCommissioning"),
            )
        for asset, prior_terms in mark["occupiedTerms"].items():
            if free:
                if prior_terms["sector"] != free_paper.BUCKET:
                    raise ValueError("AGGREGATE_BUCKET_CHANGED")
                continue
            fresh = evidence.get(asset, {})
            if (
                not fresh.get("sectorRef")
                or fresh.get("sector") != prior_terms["sector"]
                or paper.stamp(fresh["validUntil"]) <= now
            ):
                raise ValueError("OCCUPIED_SECTOR_EVIDENCE_CHANGED")
        reserve = D(md.desk_terms["cashReserveUsd"])
        hold = g["policy"].get("historicalReservation")
        if hold:
            reserve += D(hold["cashHoldUsd"])
        book = opening_book(mark, ref, base, snap, reserve, now, native)
        for r in b["ranked"]:
            if "underwriting" in r and paper.stamp(r["underwriting"]["validUntil"]) <= now:
                r.update(termsSkip="INSTRUMENT_TERMS_EXPIRED", maxQty=0)
            elif r["asset"] in quote_skips:
                r.update(termsSkip=quote_skips[r["asset"]], maxQty=0)
        # The mark accounts for every occupied sleeve position. A sourced
        # candidate sector absent from that complete map has zero sleeve exposure.
        book = book.model_copy(
            update=dict(
                sectorExposure={
                    **{r["sector"]: D(0) for r in b["ranked"] if not r.get("termsSkip")},
                    **book.sectorExposure,
                }
            )
        )
        blocked = (
            set(base["externalAssets"])
            | set(snap["externalAssets"])
            | {o["asset_id"] for o in snap["orders"]}
        )
        qs = [
            q
            for q in qs
            if q.assetId not in blocked
            and any(
                r["asset"] == q.assetId
                and r["symbol"] != "AMZN"
                and not r.get("termsSkip")
                and q.tick == D(r["tick"])
                and q.feeBound == D(r["fee"])
                and q.sector == r["sector"]
                for r in b["ranked"]
            )
        ]
        if legacy := g["policy"].get("legacyCommissioning"):
            if snap["legacyStateRef"] != mark["legacyStateRef"]:
                raise ValueError("LEGACY_STATE_CHANGED")
            # Allocate against the narrower remaining budget while preserving
            # the original ranked risk/slot accounting.
            used = D(mark["openAndReservedRisk"])
            for r in b["ranked"]:
                if r.get("termsSkip"):
                    continue
                risk = D(r["limit"]) - D(r["stop"]) + D(r["fee"])
                if r["symbol"] in ("SPY", "AMZN", "AAPL") or risk + used > min(
                    D(mark["rankedRoom"]), D(snap["rankedRoom"]), D(10)
                ):
                    r.update(termsSkip="COMBINED_PLANNED_RISK_OR_EXCLUDED", maxQty=0)
            qs = [
                q
                for q in qs
                if not any(q.assetId == r["asset"] and r.get("termsSkip") for r in b["ranked"])
            ]
        rows = morning.bounded(
            b,
            batch,
            qs,
            book,
            now,
            charge_fees_to_risk=True,
            scan_fn=_scan_fn,
            allocate_fn=_allocate_fn,
        )
        if free:
            free_paper.check_batch(book, rows)
        gid = digest([_exec_bracket, scope, desk, str(local.date()), g["id"]])
        proof_key = (
            "spyTerminalReceipt"
            if g["policy"].get("pilotPolicy") == pilot.POLICY
            else "mechanicalReceipt"
        )
        body = b | dict(
            profile=_exec_bracket,
            opening_profile=_exec_reg.get("opening_profile", ranked.PROFILE),
            standingGrant=g["id"],
            **{proof_key: proof},
            owner=settings.OWNER_SUBJECT,
            scope=scope,
            desk=desk,
            account=native,
            sourceLineage=list(lineage),
            sleeveMark=ref,
            decisions=rows,
        )
        db.add(
            RankedOpening(
                id=gid,
                scope=scope,
                account_id=desk,
                session=local.date(),
                approval=None,
                revoked=False,
                state="STANDING_ALLOCATED",
                body=body,
                result=dict(decisions=rows)
                | (
                    {"pilotFunnel": pilot.funnel(rows)}
                    if g["policy"].get("automation") == pilot.VERSION
                    else {}
                ),
            )
        )
        total = sum((r["units"] * D(r["limit"]) + D(r["fee"]) for r in rows if r["units"]), D(0))
        for r in rows:
            if not r["units"]:
                continue
            ident = digest([scope, desk, a.version, r["signalId"]])
            at = datetime.fromisoformat(b["open"])
            q = next(q for q in qs if q.assetId == r["asset"])
            p = dict(
                id=ident,
                scope=scope,
                version=a.version,
                account=native,
                desk=desk,
                asset=r["asset"],
                symbol=r["symbol"],
                units=r["units"],
                limit=r["limit"],
                stop=r["stop"],
                target=r["target"],
                tick=r["tick"],
                feeBoundUsd=r["fee"],
                **(
                    {"entryAggregateCapUsd": str(min(D(8750), book.equity * D(".35")))}
                    if free
                    else {}
                ),
                underwriting=r["underwriting"],
                quoteFeed="iex",
                session15=b["session15"],
                rank=r["rank"],
                signal=r["signalId"],
                run=run.id,
                activation=a.id,
                revision=a.revision,
                standingGrant=g["id"],
                **({"riskEpoch": base["consent"]} if "riskEpoch" in base else {}),
                **(
                    {"legacyCommissioning": legacy, "legacyStateRef": snap["legacyStateRef"]}
                    if legacy
                    else {}
                ),
                **({"historicalReservation": hold} if hold else {}),
                **(
                    {"automation": pilot.VERSION}
                    if g["policy"].get("automation") == pilot.VERSION
                    else {}
                ),
                **{proof_key: proof},
                authorizationId=gid,
                authorizationDigest=digest(body),
                allocation=ref,
                **timing.fields(b),
                entryAt=at.isoformat(),
                entryDeadline=min(
                    [
                        q.validUntil,
                        at + timedelta(minutes=1),
                        paper.stamp(r["underwriting"]["validUntil"]),
                    ]
                    + ([g["expires"]] if g["expires"] is not None else [])
                    + [
                        paper.stamp(evidence[asset]["validUntil"])
                        for asset in mark["occupiedTerms"]
                    ]
                ).isoformat(),
                cancelAt=at.replace(
                    hour=_exec_reg.get("cancel_window", (10, 0))[0],
                    minute=_exec_reg.get("cancel_window", (10, 0))[1],
                ).isoformat(),
                cashReserveUsd=str(reserve),
                otherReservedUsd=str(
                    D(mark["reservedAccountCash"])
                    + total
                    - r["units"] * D(r["limit"])
                    - D(r["fee"])
                ),
                groupMode=_exec_bracket,
                approvedFrom=at.isoformat(),
                resizeSeconds=None,
                expires=m.schedule(batch.session, date.fromisoformat(b["session15"]))[
                    date.fromisoformat(b["session15"])
                ].isoformat(),
                openingEquity=snap["accountEquity"],
                occupiedAssets=sorted(snap["externalAssets"]),
                openingOrderIds=snap["openOrderIds"],
                openingOrderDigest=digest(morning.order_identity(snap["orders"])),
                openingPositionRiskValues={
                    p["asset_id"]: p["market_value"] for p in snap["positions"]
                },
            )
            db.add(
                Position(
                    id=ident,
                    scope=scope,
                    account_id=desk,
                    state="AUTHORIZED",
                    terms=dict(plan=p, standingOpening=gid),
                )
            )
            if g["policy"].get("automation") == pilot.VERSION:
                pilot.check_plan(p, g["policy"]["pilotLimits"])
                if hold:
                    pilot.budget(
                        hold,
                        p,
                        snap["availableCash"],
                        D(mark["reservedAccountCash"]),
                        D(mark["openAndReservedRisk"]),
                    )
        await db.flush()
        return gid


async def permitted(db, row, kind, now, *, snap=None):
    p = row.terms["plan"]
    entry = kind == "ENTRY"
    if kind not in {"ENTRY", "CANCEL_PARENT", "CANCEL_GROUP", "CLOSE", "OCO"}:
        return False
    origin, proof = await authority(
        db, row.account_id, p["account"], now, origin=p["standingGrant"], entry=entry
    )
    g = await db.get(RankedOpening, row.terms["standingOpening"])
    proof_key = (
        "spyTerminalReceipt"
        if origin["policy"].get("pilotPolicy") == pilot.POLICY
        else "mechanicalReceipt"
    )
    if (
        not g
        or g.state != "STANDING_ALLOCATED"
        or g.revoked
        or g.approval
        or g.scope != row.scope
        or g.account_id != row.account_id
        or row.scope != settings.gate_scope
        or g.id != p["authorizationId"]
        or digest(g.body) != p["authorizationDigest"]
        or g.body["profile"] != p["groupMode"]
        or p["groupMode"]
        not in {v["bracket_profile"] for v in catalog.execution_registry().values()}
        or g.body["standingGrant"] != p["standingGrant"]
        or g.body[proof_key] != p[proof_key]
        or (entry and p[proof_key] != proof)
        or p["symbol"] == "AMZN"
        or not paper.stamp(p["approvedFrom"]) <= now < paper.stamp(p["expires"])
    ):
        return False
    r = g.body["decisions"][p["rank"] - 1]
    if (
        [r[k] for k in ("signalId", "asset", "symbol", "units", "limit", "stop", "target", "fee")]
        != [
            p[k]
            for k in (
                "signal",
                "asset",
                "symbol",
                "units",
                "limit",
                "stop",
                "target",
                "feeBoundUsd",
            )
        ]
        or row.id != p["id"]
        or row.id
        != digest([row.scope, row.account_id, p.get("version", ranked.VERSION), p["signal"]])
    ):
        return False
    if not entry:
        return bool(
            await db.scalar(
                select(Write.id).where(
                    Write.position_id == row.id, Write.command["kind"].as_string() == "ENTRY"
                )
            )
        )
    if origin["policy"].get("automation") == pilot.VERSION:
        pilot.check_plan(p, origin["policy"]["pilotLimits"])
        if snap is None or p.get("automation") != pilot.VERSION:
            raise ValueError("PILOT_FRESH_HANDOFF_BOOK_REQUIRED")
        if D(snap["availableCash"]) < D(p["limit"]) * p["units"] + D(p["feeBoundUsd"]):
            raise ValueError("PILOT_CASH_PLUS_FEES_UNAVAILABLE")
        hold = origin["policy"].get("historicalReservation")
        if p.get("historicalReservation") != hold:
            raise ValueError("PILOT_RESERVATION_CHANGED")
        if hold:
            pilot.budget(hold, p, snap["availableCash"], D(p["otherReservedUsd"]))
        await pilot.admission(
            db,
            row.scope,
            row.account_id,
            p["account"],
            now,
            origin["policy"]["pilotLimits"],
            own=row.id,
            snap=snap,
            hold=hold,
            forward="riskEpoch" in p,
            legacy=origin["policy"].get("legacyCommissioning"),
        )
        if origin["policy"].get("legacyCommissioning"):
            from app.services.protected_commissioning import guard_handoff

            guard_handoff(origin["policy"]["legacyCommissioning"], p, snap)
        if "riskEpoch" in p:
            from app.services.pilot_cost_ledger import loss_headroom

            if loss_headroom(snap["v2Ledger"], now.astimezone(m.ET).date()) - D(
                p["feeBoundUsd"]
            ) <= -D(origin["policy"]["pilotLimits"]["dailyRealizedLossUsd"]):
                raise ValueError("V2_DAILY_COST_CAPACITY_EXHAUSTED")
    if (
        timing.fields(p) != timing.fields(origin["policy"])
        or timing.fields(g.body) != timing.fields(p)
        or not timing.due(now, origin["policy"])
        or paper.stamp(p["entryAt"]) != timing.start(now, origin["policy"])
    ):
        return False
    if not paper.stamp(p["entryAt"]) <= now < paper.stamp(p["entryDeadline"]):
        return False
    if (
        p.get("underwriting") != r.get("underwriting")
        or not p.get("underwriting")
        or paper.stamp(p["underwriting"]["validUntil"]) <= now
    ):
        return False
    mark, ref, _ = await risk_mark(db, row.account_id, p["account"], now, proof)
    await commitments(db, row.account_id, p["account"], mark, now, g.id)
    a, run, published, md = await sources(
        db, row.account_id, now, p["underwriting"].get("feePolicy") == free_paper.VERSION
    )
    if ref != p["allocation"] or g.body["sourceLineage"] != [
        a.id,
        a.revision,
        run.id,
        published.id,
        md.revision,
        digest(md.desk_terms),
    ]:
        return False
    siblings = (
        await db.scalars(
            select(Position).where(Position.terms["standingOpening"].as_string() == g.id)
        )
    ).all()
    return not any(
        x.id != row.id
        and (
            x.state
            in {"RECONCILE", "DISPATCH_UNKNOWN", "EXIT_PENDING", "BRACKET_PARTIAL_UNPROTECTED"}
            or (
                x.terms["plan"]["rank"] < p["rank"]
                and x.state not in {"PROTECTED", "CLOSED", "ENTRY_SKIPPED", "ENTRY_WORKING"}
            )
        )
        for x in siblings
    )


async def fenced_send(engine, scope, send):
    async with engine.connect() as cx:
        try:
            await cx.execute(
                text("select pg_advisory_lock(hashtextextended('pv-submit:'||:s,0))"), dict(s=scope)
            )
            await cx.commit()
            async with asyncio.timeout(8):
                await send()
        finally:
            await cx.invalidate()


async def tick(desk, native, *, sessions=async_session_factory, clock=lambda: datetime.now(UTC)):
    """Dedicated worker hook. Always reconcile older positions before a fresh opening."""
    from app.momentum_worker import cycle
    from app.services.momentum_pnl import FINAL_FEES

    worker_binding(native)
    from app.services import one_shot_validation as validation
    from app.services import standing_sleeve

    if settings.PAPER_COST_STATEMENT_DIR:
        from app.services.momentum_pnl import reconcile_closed

        async with sessions.begin() as db:
            pending = (
                await db.scalars(
                    select(Position)
                    .where(
                        Position.scope == settings.gate_scope,
                        Position.account_id == desk,
                        Position.state == "CLOSED",
                        Position.terms["plan"]["groupMode"]
                        .as_string()
                        .in_([v["bracket_profile"] for v in catalog.execution_registry().values()]),
                        Position.observation["realizedNetUsd"].as_string().is_(None),
                    )
                    .with_for_update(skip_locked=True)
                )
            ).all()
            for closed in pending:
                await reconcile_closed(db, closed)
    for scope, bound_desk, account, ident, _ in tuple(FINAL_FEES):
        if (scope, bound_desk, account) != (settings.gate_scope, desk, native):
            continue
        async with sessions() as db:
            pos = await db.get(Position, ident)
            due = (
                pos
                and pos.state == "CLOSED"
                and pos.scope == scope
                and pos.account_id == desk
                and pos.terms["plan"]["groupMode"]
                in {v["bracket_profile"] for v in catalog.execution_registry().values()}
                and (pos.observation or {}).get("realizedNetUsd") is None
            )
        if due:
            await cycle(ident, sessions=sessions, clock=clock)

    async def outstanding():
        async with sessions() as db:
            kind = Position.terms["plan"]["automation"].as_string()
            return (
                await db.scalars(
                    select(Position.id)
                    .where(
                        Position.scope == settings.gate_scope,
                        Position.account_id == desk,
                        (
                            Position.terms["plan"]["groupMode"]
                            .as_string()
                            .in_(
                                [
                                    v["bracket_profile"]
                                    for v in catalog.execution_registry().values()
                                ]
                            )
                            & (
                                kind == pilot.VERSION
                                if settings.PAPER_RANKED_PILOT_WORKER
                                else kind.is_(None)
                            )
                        )
                        | (
                            (Position.terms["plan"]["groupMode"].as_string() == validation.PROFILE)
                            if settings.PAPER_RANKED_PILOT_WORKER
                            else False
                        ),
                        Position.state.not_in(["CLOSED", "ENTRY_SKIPPED"]),
                    )
                    .order_by(
                        Position.terms["plan"]["entryAt"].as_string(),
                        Position.terms["plan"]["rank"].as_integer(),
                    )
                )
            ).all()

    seen = await outstanding()
    for ident in seen:
        await cycle(ident, sessions=sessions, clock=clock)
    snap = await standing_sleeve.capture(desk, native, sessions=sessions, clock=clock)
    if (
        settings.PAPER_RANKED_PILOT_WORKER
        and clock().astimezone(m.ET).hour == 10
        and clock().astimezone(m.ET).minute < 5
    ):
        seeded = await validation.seed(desk, native, sessions, clock)
        if seeded:
            await cycle(seeded, sessions=sessions, clock=clock)
    if snap is None or not timing.possible(clock()):
        return
    async with sessions() as db:
        g = await grant.active(db, settings.gate_scope, desk, native, clock())
    if g["policy"].get("pilotPolicy") == pilot.POLICY:
        snap = await pilot.corroborate(
            sessions,
            settings.gate_scope,
            desk,
            native,
            snap,
            clock,
            hold=g["policy"].get("historicalReservation"),
            legacy=g["policy"].get("legacyCommissioning"),
        )
    # Do not change the mark consumed by an already allocated batch during handoff.
    async with sessions.begin() as db:
        await db.execute(FENCE, dict(s=settings.gate_scope))
        if await db.scalar(
            select(RankedOpening.id).where(
                RankedOpening.scope == settings.gate_scope,
                RankedOpening.account_id == desk,
                RankedOpening.session == clock().astimezone(m.ET).date(),
            )
        ):
            return
        grant_row, _ = await authority(db, desk, native, clock())
        if not timing.due(clock(), grant_row["policy"]):
            return
        await standing_sleeve.publish(db, desk, native, snap, clock())

    async def captured(account):
        if account != snap["native"]:
            raise ValueError("SLEEVE_SAMPLE_ACCOUNT_CHANGED")
        return snap

    if await opening(desk, native, sessions=sessions, clock=clock, sample=captured):
        for ident in await outstanding():
            if ident not in seen:
                await cycle(ident, sessions=sessions, clock=clock)
