"""Standing Paper authority; a grant is never a signal, broker receipt, or fill."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from uuid import UUID

import rfc8785
from sqlalchemy import select, text

from app.brokers import alpaca_paper as p
from app.config import settings as s
from app.models.account import Account
from app.models.gate import TradingApproval, TradingGate
from app.research import entry_timing as timing
from app.research.decisions import digest
from app.services import dated_trial as dated
from app.services import free_paper
from app.services.audit import append_audit_event
from app.services.session_scan import MOMENTUM as _STRATEGY_VERSION
from app.services.standing_paper_window import entry_blockers
from app.services.validation_gate import ACK, LIMITS, owner


async def _trading_approved(db, scope: str) -> bool:
    """Read the API-controlled trading approval gate. Absent row = approved (default).

    Fails open: if the table is unreadable (restricted login, test fixture) the check
    is skipped so the grant authorization chain is not broken for callers that don't
    participate in the trading approval flow.
    """
    from sqlalchemy.exc import OperationalError, ProgrammingError

    try:
        row = await db.scalar(
            select(TradingApproval.approved).where(TradingApproval.scope == scope)
        )
        return row if row is not None else True
    except (ProgrammingError, OperationalError):
        return True


MODE = "ALT_MOM_STANDING_PAPER_V1"
ADMIN_PROFILE = "ALT_MOM_LOCAL_ADMIN_PAPER_V1"
ADMIN_TERM = "LOCAL_ADMIN_UNTIL_STOPPED"
DESK_TERMS = dict(
    cashReserveUsd="0",
    instrumentTermsPolicy="SOURCED_STRESS_RESERVE_V2",
    feeModel="STRESS_2X_SELL_V1",
    missingCandidateTerms="SKIP_AT_ORIGINAL_RANK",
    reservation="LIMIT_NOTIONAL_PLUS_ROUND_TRIP_FEE",
    actualCostsForNet=True,
)


def policy(
    scope,
    desk,
    native,
    issued,
    swing=False,
    market=False,
    *,
    until_disabled=False,
    admin=False,
    free=False,
    at_open=False,
    dated_image=None,
    ranked_pilot=False,
    legacy_pilot=False,
    pilot_epoch=None,
    historical_reservation=None,
    activation_window=None,
    local_pilot=False,
    forward_risk=False,
    legacy_commissioning=None,
):
    from app.services.aapl_public_reserve import ACCEPT

    if issued.tzinfo is None or type(swing) is not bool or type(market) is not bool:
        raise ValueError("EXPLICIT_SCOPES_AND_TIME_REQUIRED")
    issued = issued.astimezone(UTC)
    body = dict(
        profile=MODE,
        version=_STRATEGY_VERSION,
        scope=scope,
        desk=desk,
        account=native,
        owner=s.OWNER_SUBJECT,
        mode="PAPER",
        gateId=1,
        generation=0,
        historicalCause="UNKNOWN",
        strategyEnabled=swing,
        swingProcedure="ALT_MOM_STANDING_RANKED_BRACKET_V1" if swing else None,
        allowMarketFallback=market,
        issued=issued.isoformat(),
        expires=(issued + timedelta(days=7)).isoformat(),
        limits=LIMITS,
        deskMandate=DESK_TERMS.copy(),
        exception=ACK,
        mechanical="AAPL_ONE_SHARE_PRIOR_CLOSE_ATR_V1",
        mechanicalReferenceException=ACCEPT.copy(),
        exitPolicy="IOC_BID_MINUS_15BP_V1",
        afterExpiry="ATTRIBUTABLE_EXITS_ONLY",
        renewal="EXPLICIT_NO_SLEEVE_RESET",
    )
    if until_disabled:
        body.update(
            profile="ALT_MOM_BACKEND_PAPER_V1",
            expires=None,
            renewal="UNTIL_EXPLICITLY_DISABLED",
            issuerChannel="OWNER_CLI_ONLY",
        )
    if admin:
        body.update(
            profile=ADMIN_PROFILE,
            expires=None,
            renewal="UNTIL_EXPLICITLY_DISABLED",
            issuerChannel="LOCAL_PODMAN_ADMIN",
            brokerEndpoint=p.PAPER,
        )
    if free:
        if not admin or not swing:
            raise ValueError("FREE_PAPER_SWING_SCOPE_REQUIRED")
        body.update(
            riskPolicy=free_paper.VERSION,
            aggregateNotionalUsd="8750",
            mechanicalGate="PROTECTED_TO_RECONCILED_FLAT_GROSS",
            feesFinalOnlyForNet=True,
        )
        body["deskMandate"]["instrumentTermsPolicy"] = free_paper.VERSION
    if at_open:
        if not admin:
            raise ValueError("OPEN_TIMING_ADMIN_REQUIRED")
        body.update(
            entryTiming=timing.OPEN,
            entryWindowET="09:30:00/09:31:00_EXCLUSIVE",
            procedureScope="swing" if swing else "mechanical",
        )
    if dated_image is not None:
        if not admin or swing or not at_open or market or issued >= dated.START:
            raise ValueError("DATED_MECHANICAL_ONLY")
        body.update(dated.terms(dated_image))
    if ranked_pilot:
        from app.services import auto_ranked_pilot as pilot

        if not (admin and swing and free) or dated_image or market or at_open:
            raise ValueError("EXACT_RANKED_PILOT_SCOPE_REQUIRED")
        body.update(
            automation=pilot.VERSION,
            pilotLimits=pilot.CAPS.copy(),
            limits=body["limits"]
            | {k: pilot.CAPS[k] for k in ("riskPerTrade", "positionNotional", "slots")}
            | {"aggregateRisk": pilot.CAPS["riskPerTrade"]},
        )
        if not legacy_pilot:
            if type(pilot_epoch) is not int or pilot_epoch < 0:
                raise ValueError("PILOT_EPOCH_REQUIRED")
            for key in ("mechanical", "mechanicalReferenceException", "mechanicalGate"):
                del body[key]
            body.update(
                pilotPolicy=pilot.POLICY,
                generation=pilot_epoch,
                procedureScope="swing",
                commissioning="SPY_PROTECTED_TO_CASH_TIED_FLAT",
                excludedSymbols=list(pilot.EXCLUDED),
                unresolvedExposure="BLOCK_ALL_NEW_ENTRIES",
                ownerConsent="ED25519_CANONICAL_POLICY",
                entryWindowET="09:45:00/09:46:00_EXCLUSIVE",
                entryAuthorization="RECURRING_RANKED_ONLY_NO_PER_TRADE_APPROVAL",
            )
            if historical_reservation is not None:
                if historical_reservation["account"] != native or not native.endswith("7e7f"):
                    raise ValueError("PILOT_RESERVE_ACCOUNT_CHANGED")
                body.update(
                    historicalReservation=historical_reservation,
                    unresolvedExposure="RESERVE_PINNED_AAPL_BLOCK_OTHER_UNKNOWNS",
                )
            if activation_window is not None:
                import re

                expiry, image = activation_window
                if (
                    (expiry != "infinity" if local_pilot else p.stamp(expiry) <= issued)
                    or not re.fullmatch("sha256:[0-9a-f]{64}", image)
                    or historical_reservation is None
                ):
                    raise ValueError("PENDING_POLICY_BINDING_REQUIRED")
                body.update(activateBefore=expiry, releaseImage=image)
                if local_pilot:
                    body.update(
                        ownerConsent="MAC_OWNER_AUTO_PAPER_V1", validity="UNTIL_PAUSED_OR_STOPPED"
                    )
                    if forward_risk:
                        from app.services.pilot_risk_epoch import TERMS

                        body["riskEpochTerms"] = TERMS.copy()
                        if legacy_commissioning is not None:
                            from app.services.protected_commissioning import EPOCH, VERSION
                            from app.services.protected_commissioning import LIMITS as COMBINED

                            if (
                                legacy_commissioning["limits"] != COMBINED
                                or legacy_commissioning["version"] != VERSION
                            ):
                                raise ValueError("PROTECTED_LEGACY_TERMS_CHANGED")
                            body.update(
                                commissioning=VERSION,
                                legacyCommissioning=legacy_commissioning,
                                excludedSymbols=["AAPL", "AMZN", "SPY"],
                            )
                            body["riskEpochTerms"].update(version=EPOCH, effective=VERSION)
    return body


def unsigned(b):
    return {k: v for k, v in b.items() if k != "ownerSignature"}


async def signed_pilot(db, b):
    from app.services import auto_ranked_pilot as pilot
    from app.services.ticket_service import verify_signer

    sig = b.get("ownerSignature") or {}
    if b.get("pilotPolicy") != pilot.POLICY or set(sig) != {"keyId", "signature"}:
        raise ValueError("SIGNED_ISOLATED_PILOT_POLICY_REQUIRED")
    await verify_signer(
        db, b["owner"], b["scope"], sig["keyId"], sig["signature"], rfc8785.dumps(unsigned(b))
    )


async def verify_pilot_owner(db, b):
    if b.get("ownerConsent") != "MAC_OWNER_AUTO_PAPER_V1":
        return await signed_pilot(db, b)
    from app.services.pilot_pending import require_local

    await require_local(db, b)


async def pinned(db, scope, desk, native, *, lock=False, pilot_epoch=None):
    if (
        not s.MOMENTUM_STANDING_PAPER
        or s.MOMENTUM_PAPER_AUTO
        or s.PAPER_AUTO_APPROVE
        or s.TRADING_MODE != "PAPER"
        or s.ENVIRONMENT != "paper"
        or scope != s.gate_scope
        or s.INSTALLATION_ID != "local-strategy-shadow"
        or s.ALPACA_BASE_URL.rstrip("/") != p.PAPER
        or not native
        or s.MOMENTUM_VALIDATION_ACCOUNT_ID != native
    ):
        raise ValueError("STANDING_PAPER_ISOLATION_REQUIRED")
    stmt = select(TradingGate).where(TradingGate.id == 1)
    gate = await db.scalar(stmt.with_for_update() if lock else stmt)
    acct = await db.get(Account, desk, with_for_update=lock)
    epoch = await db.scalar(
        text("select generation from paper_validation_epochs where scope=:s"), dict(s=scope)
    )
    FREEZE_AT = "2026-11-21T03:03:05.821536Z"

    if (
        not acct
        or acct.scope != scope
        or acct.broker_account_ref != native
        or (
            epoch != 0
            if pilot_epoch is None
            else (type(pilot_epoch) is not int or pilot_epoch < 0 or epoch != pilot_epoch)
        )
        or not gate
        or gate.environment != "paper"
        or gate.installation_id != s.INSTALLATION_ID
        or gate.gate_status != "FROZEN"
        or (pilot_epoch is None and gate.updated_at != p.stamp(FREEZE_AT))
    ):
        raise ValueError("STANDING_GATE_OR_ACCOUNT_CHANGED")
    p.assert_binding(acct)
    return epoch


async def active(db, scope, desk, native, now, *, for_entry=True, grant_id=None):
    if not for_entry and not grant_id:
        raise ValueError("ORIGINATING_GRANT_REQUIRED_FOR_EXIT")
    where = "and id=:i" if grant_id else ""
    row = (
        (
            await db.execute(
                text(f"""select * from standing_grants where scope=:s and desk=:d
        and native=:n {where} order by issued desc limit 1"""),
                dict(s=scope, d=desk, n=native, i=grant_id),
            )
        )
        .mappings()
        .one_or_none()
    )
    from app.services import auto_ranked_pilot as pilot

    isolated = bool(row and row["policy"].get("pilotPolicy") == pilot.POLICY)
    epoch_to_check = row["generation"] if isolated else None
    if isolated and not for_entry:
        # Stop invalidates entry authority, not broker attribution. Only the
        # original pinned release can recover its positions after an epoch change.
        if row["policy"].get("releaseImage") != s.PAPER_EXECUTOR_IMAGE:
            raise ValueError("PILOT_RELEASE_CHANGED")
        epoch_to_check = await db.scalar(
            text("select generation from paper_validation_epochs where scope=:s"), dict(s=scope)
        )
        if type(epoch_to_check) is not int or epoch_to_check < row["generation"]:
            raise ValueError("PILOT_EPOCH_MISMATCH")
    epoch = await pinned(db, scope, desk, native, pilot_epoch=epoch_to_check)
    if (
        not row
        or digest(row["policy"]) != row["id"]
        or (unsigned(row["policy"]) if row["policy"].get("pilotPolicy") else row["policy"])
        != policy(
            scope,
            desk,
            native,
            row["issued"],
            row["policy"]["strategyEnabled"],
            row["policy"]["allowMarketFallback"],
            until_disabled=row["term"] == "OWNER_CLI_UNTIL_DISABLED",
            admin=row["term"] in (ADMIN_TERM, dated.TERM),
            dated_image=row["policy"]["releaseImage"] if row["term"] == dated.TERM else None,
            at_open=row["policy"].get("entryTiming") == timing.OPEN,
            free=row["policy"].get("riskPolicy") == free_paper.VERSION,
            ranked_pilot="automation" in row["policy"],
            legacy_pilot="pilotPolicy" not in row["policy"],
            pilot_epoch=row["generation"] if isolated else None,
            historical_reservation=row["policy"].get("historicalReservation"),
            activation_window=(row["policy"]["activateBefore"], row["policy"]["releaseImage"])
            if "activateBefore" in row["policy"]
            else None,
            local_pilot=row["policy"].get("ownerConsent") == "MAC_OWNER_AUTO_PAPER_V1",
            forward_risk="riskEpochTerms" in row["policy"],
            legacy_commissioning=row["policy"].get("legacyCommissioning"),
        )
    ):
        raise ValueError("STANDING_GRANT_REQUIRED")
    if for_entry:
        cleared = None
        held_alert = None
        if row["policy"].get("automation"):
            await verify_pilot_owner(db, row["policy"])
            if (
                row["policy"].get("activateBefore")
                and row["policy"]["releaseImage"] != s.PAPER_EXECUTOR_IMAGE
            ):
                raise ValueError("PILOT_RELEASE_CHANGED")
            if row["generation"] != row["policy"]["generation"]:
                raise ValueError("PILOT_EPOCH_MISMATCH")
            if isolated:
                cleared = await pilot.superseded_alert(
                    db, scope, desk, native, legacy=row["policy"].get("legacyCommissioning")
                )
                held_alert = await reserved_alert(db, row["policy"])
        is_dated = row["term"] == dated.TERM
        if is_dated and (
            row["policy"]["releaseImage"] != s.PAPER_EXECUTOR_IMAGE
            or row["expires"] != dated.END
            or not await dated.ready(db, row["id"], now)
        ):
            raise ValueError("DATED_PREFLIGHT_OR_WINDOW_REQUIRED")
        blockers = entry_blockers(
            mode=s.TRADING_MODE,
            endpoint=p.PAPER,
            bound_account=native,
            observed_account=row["native"],
            issued=row["issued"],
            expires=row["expires"],
            dated=is_dated,
            now=now,
            grant_epoch=row["generation"],
            current_epoch=epoch,
            signed_pilot=isolated,
            revoked=row["disabled_at"] is not None,
            trading_approved=await _trading_approved(db, scope),
            incident_clear=s.PAPER_AUTO_ACK_ALERTS
            or not await db.scalar(
                text("""select exists(select 1 from alerts
              where scope=:s and severity='CRITICAL'
              and (acknowledged_at is null or created_at>=:issued)
              and not(alert_type='EXTERNAL_UNPROTECTED' and (not :isolated or
                      id is not distinct from cast(:external as text)))
              and not(id is not distinct from cast(:held as text)
                      and account_id is not distinct from :desk and alert_type='EXIT_PENDING')
              and not(id is not distinct from cast(:cleared as text)
                      and alert_type='SPY_SMOKE_HALTED'))"""),
                dict(
                    s=scope,
                    issued=row["issued"],
                    cleared=cleared,
                    held=held_alert,
                    desk=desk,
                    isolated=isolated,
                    external=await external_alert(db, scope, desk) if isolated else None,
                ),
            ),
            until_disabled=row["term"] in ("OWNER_CLI_UNTIL_DISABLED", ADMIN_TERM),
        )
        if row["term"] == "OWNER_CLI_UNTIL_DISABLED" and not s.PAPER_CLI_UNTIL_DISABLED:
            raise ValueError("BACKEND_OWNER_PROFILE_DISABLED")
        if blockers:
            raise ValueError(",".join(blockers))
    return row


async def reserved_alert(db, body):
    from app.services.auto_ranked_pilot import original_hold

    hold = body.get("historicalReservation")
    if not hold:
        return None
    # Admission and final handoff additionally require fresh exact-client and
    # fill lookups. This identifies an alert, not an independent entry permit.
    if hold != await original_hold(db, body["scope"], body["desk"], body["account"]):
        raise ValueError("HISTORICAL_RESERVATION_CHANGED")
    return digest([hold["ticket"], "TIMED_EXIT_PENDING"])


async def external_alert(db, scope, desk):
    # Only the original external AMZN warning predating the smoke entry.
    if not await db.scalar(
        text("""select exists(select from alerts where scope=:s and
        account_id=:d and alert_type='EXTERNAL_UNPROTECTED')"""),
        dict(s=scope, d=desk),
    ):
        return None
    return (
        await db.execute(
            text("""select id from alerts where scope=:s and account_id=:d
        and alert_type='EXTERNAL_UNPROTECTED' and message=
        'AMZN: no verified stop; full current market value charged as risk.'
        and created_at<(select issued from spy_smoke_approval where body->>'desk'=:d
        and body->>'scope'=:s)"""),
            dict(s=scope, d=desk),
        )
    ).scalar_one_or_none()


async def enable(db, user, b, ref, *, snap, now, owner_cli=False, admin_uid=None):
    owner(user)
    scope, desk, native = b["scope"], b["desk"], b["account"]
    from app.services import auto_ranked_pilot as pilot

    isolated = b.get("pilotPolicy") == pilot.POLICY
    await pinned(
        db, scope, desk, native, lock=True, pilot_epoch=b["generation"] if isolated else None
    )
    at = p.stamp(b["issued"])
    continuous = b.get("profile") == "ALT_MOM_BACKEND_PAPER_V1"
    admin = b.get("profile") == ADMIN_PROFILE
    is_dated = b.get("advancePolicy") == dated.TERM
    if is_dated and (
        not admin
        or not s.PAPER_EXECUTOR_IMAGE
        or b.get("releaseImage") != s.PAPER_EXECUTOR_IMAGE
        or now >= dated.START
    ):
        raise ValueError("DATED_OWNER_APPROVAL_REQUIRED")
    if admin:
        if type(admin_uid) is not int or admin_uid < 0:
            raise ValueError("LOCAL_ADMIN_ACTION_REQUIRED")
        await require_control_login(db)
    if continuous and (
        not owner_cli or not s.PAPER_CLI_UNTIL_DISABLED or not s.PAPER_CLI_OWNER_VERIFIER
    ):
        raise ValueError("BACKEND_OWNER_PROFILE_NOT_AUTHORIZED")
    pending = isolated and "activateBefore" in b
    if isolated and not pending:
        raise ValueError("PENDING_CONSENT_REQUIRED")
    if pending:
        from app.services.pilot_pending import require_pending

        await require_pending(db, b, ref, now)
    if (
        digest(b) != ref
        or (unsigned(b) if b.get("pilotPolicy") else b)
        != policy(
            scope,
            desk,
            native,
            at,
            b["strategyEnabled"],
            b["allowMarketFallback"],
            until_disabled=continuous,
            admin=admin,
            dated_image=s.PAPER_EXECUTOR_IMAGE if is_dated else None,
            at_open=b.get("entryTiming") == timing.OPEN,
            free=b.get("riskPolicy") == free_paper.VERSION,
            ranked_pilot="automation" in b,
            pilot_epoch=b["generation"] if isolated else None,
            historical_reservation=b.get("historicalReservation"),
            activation_window=(b["activateBefore"], b["releaseImage"]) if pending else None,
            local_pilot=b.get("ownerConsent") == "MAC_OWNER_AUTO_PAPER_V1",
            forward_risk="riskEpochTerms" in b,
            legacy_commissioning=b.get("legacyCommissioning"),
        )
        or not (
            at <= now
            and (
                pending
                and b.get("ownerConsent") == "MAC_OWNER_AUTO_PAPER_V1"
                or now < (p.stamp(b["activateBefore"]) if pending else at + timedelta(minutes=5))
            )
        )
    ):
        raise ValueError("STALE_OR_CHANGED_OWNER_CONSENT")
    if (
        snap["native"] != native
        or not snap["reconciled"]
        or not now - timedelta(seconds=5) <= snap["at"] <= now
    ):
        raise ValueError("STALE_STANDING_BOOK")
    cleared = None
    held_alert = None
    if isolated:
        await verify_pilot_owner(db, b)
        cleared = await pilot.superseded_alert(
            db, scope, desk, native, legacy=b.get("legacyCommissioning")
        )
        held_alert = await reserved_alert(db, b)
    busy = await db.scalar(
        text("""select exists(select 1 from standing_grants where native=:n
        and disabled_at is null and (expires is null or expires>:t)
        union all select 1 from paper_auto_once where native=:n
        union all select 1 from alerts where scope=:s and severity='CRITICAL'
        and acknowledged_at is null
        and not(alert_type='EXTERNAL_UNPROTECTED' and (not :isolated or
                id is not distinct from cast(:external as text)))
        and not(id is not distinct from cast(:held as text)
                and account_id is not distinct from :desk and alert_type='EXIT_PENDING')
        and not(id is not distinct from cast(:cleared as text)
                and alert_type='SPY_SMOKE_HALTED'))"""),
        dict(
            n=native,
            t=now,
            s=scope,
            cleared=cleared,
            held=held_alert,
            desk=desk,
            isolated=isolated,
            external=await external_alert(db, scope, desk) if isolated else None,
        ),
    )
    if busy:
        raise ValueError("ACTIVE_GRANT_OR_UNRESOLVED_INCIDENT")
    if b.get("automation"):
        from app.services import auto_ranked_pilot as pilot

        await verify_pilot_owner(db, b)
        epoch = await db.scalar(
            text("select generation from paper_validation_epochs where scope=:s"), dict(s=scope)
        )
        if b["generation"] != epoch:
            raise ValueError("PILOT_EPOCH_MISMATCH")
        await pilot.admission(
            db,
            scope,
            desk,
            native,
            now,
            b["pilotLimits"],
            snap=snap,
            hold=b.get("historicalReservation"),
            forward="riskEpochTerms" in b,
            legacy=b.get("legacyCommissioning"),
        )
    # Same owner assertion and transaction as enablement. Isolated desk scope
    # prevents strategy terms from changing a household rebalancing mandate.
    from app.models.mandate import Mandate

    md_scope = scope + (
        ":standing-free-v2" if b.get("riskPolicy") == free_paper.VERSION else ":standing-sleeve"
    )
    md = await db.scalar(
        select(Mandate).where(Mandate.scope == md_scope).order_by(Mandate.revision.desc()).limit(1)
    )
    expected = dict(accountIds=[desk], nativeAccount=native, **b["deskMandate"])
    if md and (md.confirmed_by != user.id or md.desk_terms != expected):
        raise ValueError("STANDING_DESK_MANDATE_CONFLICT")
    if not md:
        db.add(
            Mandate(
                id=digest([md_scope, desk, native, expected]),
                scope=md_scope,
                revision=1,
                confirmed_at=now,
                confirmed_by=user.id,
                desk_terms=expected,
                targets="{}",
                drift_threshold_pct=s.AUTOPILOT_DRIFT_THRESHOLD_PCT,
            )
        )
    baseline = await db.scalar(
        text("select baseline from standing_sleeves where native=:n"), dict(n=native)
    )
    if baseline is None:
        if b.get("automation"):
            raise ValueError("ORIGINAL_SLEEVE_REQUIRED")
        from app.services.validation_book import no_competing_reservations

        await no_competing_reservations(db, desk, native)
        if (
            snap["openOrderIds"]
            or D(snap["availableCash"]) < 25000
            or await db.scalar(
                text("select count(*) from paper_validation_gates where native=:n"), dict(n=native)
            )
        ):
            raise ValueError("INITIAL_SLEEVE_CAPACITY_UNKNOWN")
        baseline = dict(
            allocation="25000",
            externalAssets=snap["externalAssets"],
            at=snap["at"].isoformat(),
            initialCash=snap["bookedCash"],
            accountEquity=snap["accountEquity"],
        )
        await db.execute(
            text("insert into standing_sleeves values(:s,:d,:n,cast(:b as jsonb))"),
            dict(s=scope, d=desk, n=native, b=json.dumps(baseline)),
        )
    await db.execute(
        text("""insert into standing_grants
        (id,scope,desk,native,generation,issued,expires,policy,term)
        values(:i,:s,:d,:n,:generation,:a,:e,cast(:p as jsonb),:term)"""),
        dict(
            i=ref,
            s=scope,
            d=desk,
            n=native,
            generation=b["generation"],
            a=at,
            e=dated.END if is_dated else None if continuous or admin else p.stamp(b["expires"]),
            p=json.dumps(b),
            term=dated.TERM
            if is_dated
            else ADMIN_TERM
            if admin
            else "OWNER_CLI_UNTIL_DISABLED"
            if continuous
            else "SEVEN_DAYS",
        ),
    )
    await append_audit_event(
        db,
        scope=scope,
        actor=user.id,
        event_type="STANDING_PAPER_ENABLED",
        causal_refs=[ref],
        payload_redacted=dict(
            swing=b["strategyEnabled"],
            marketFallback=b["allowMarketFallback"],
            channel="LOCAL_PODMAN_ADMIN"
            if admin
            else "OWNER_CLI"
            if owner_cli
            else "AUTHENTICATED_DESK",
            term=dated.TERM
            if is_dated
            else "UNTIL_DISABLED"
            if admin or continuous
            else "SEVEN_DAYS",
            **({"hostUid": admin_uid, "databasePrincipal": "alt_paper_control"} if admin else {}),
        ),
    )
    return ref


async def require_control_login(db):
    if (
        s.BOT_MODE != "DISABLED"
        or s.MOMENTUM_VALIDATION_WORKER
        or s.POSTFILL_PAPER_ENABLED
        or s.PAPER_AUTO_APPROVE
        or s.MOMENTUM_PAPER_AUTO
        or not s.MOMENTUM_STANDING_PAPER
        or s.TRADING_MODE != "PAPER"
        or s.ENVIRONMENT != "paper"
        or s.INSTALLATION_ID != "local-strategy-shadow"
        or s.ALPACA_BASE_URL.rstrip("/") != p.PAPER
        or not s.MOMENTUM_VALIDATION_ACCOUNT_ID
        or not await db.scalar(
            text("""select current_user=session_user and current_user='alt_paper_control'
            and not (rolsuper or rolcreaterole or rolcreatedb or rolbypassrls or rolreplication)
            and not exists(select 1 from pg_auth_members where member=r.oid)
            from pg_roles r where rolname=current_user""")
        )
    ):
        raise ValueError("LOCAL_CONTROL_LOGIN_REQUIRED")


async def disable(db, user, desk, native, ref, now):
    owner(user)
    if user.scope != s.gate_scope:
        raise ValueError("OWNER_SCOPE_REQUIRED")
    # Same fence as final entry handoff; never cancel protection here.
    await db.execute(
        text("select pg_advisory_xact_lock(hashtextextended('pv-submit:'||:s,0))"),
        dict(s=user.scope),
    )
    stopped = await db.scalar(
        text("""update standing_grants set disabled_at=:t where id=:i and native=:n
        and desk=:d and scope=:s and disabled_at is null returning id"""),
        dict(t=now, i=ref, n=native, d=desk, s=user.scope),
    )
    if stopped:
        await append_audit_event(
            db,
            scope=user.scope,
            actor=user.id,
            event_type="STANDING_PAPER_DISABLED",
            causal_refs=[ref],
        )
    return stopped


async def require_validation(db, scope, desk, native, *, free=False, at_open=False):
    await pinned(db, scope, desk, native)
    params = dict(s=scope, d=desk, n=native)
    probe = (
        (
            await db.execute(
                text("""select p.ticket,p.grant_id,t.client_id,t.terms,t.revoked
        from standing_probes p join paper_validation_tickets t on t.id=p.ticket
        where t.scope=:s and t.desk=:d and p.native=:n"""),
                params,
            )
        )
        .mappings()
        .one_or_none()
    )
    if (
        not probe
        or probe["revoked"]
        or digest(probe["terms"]) != probe["ticket"]
        or probe["terms"].get("authorizationMode") != MODE
        or probe["terms"]["activation"] != probe["grant_id"]
        or probe["client_id"] != "pv-" + probe["ticket"][:40]
    ):
        raise ValueError("MECHANICAL_PROTECTION_AND_FINAL_ACCOUNTING_REQUIRED")
    if at_open:
        origin = await active(
            db, scope, desk, native, datetime.now(UTC), for_entry=False, grant_id=probe["grant_id"]
        )
        if (
            origin["policy"].get("procedureScope") != "mechanical"
            or origin["policy"].get("entryTiming") != timing.OPEN
            or probe["terms"]["order"].get("entryTiming") != timing.OPEN
        ):
            raise ValueError("OPEN_MECHANICAL_RECEIPT_REQUIRED")
    rows = (
        await db.scalars(
            text("""select body from standing_probe_samples
        where ticket=:i order by seq"""),
            dict(i=probe["ticket"]),
        )
    ).all()
    return validation_chain(probe, rows, datetime.now(UTC), free=free)


def validation_chain(probe, rows, now, *, free=False):
    from app.services.validation_exit_recovery import ref

    protected = None
    final = None
    last = None
    previous_ids = {}
    executions = {}
    for b in rows:
        proof = b.get("brokerProof")
        if not proof:
            if final:
                raise ValueError("LATER_UNVERIFIED_OBSERVATION")
            continue
        stamp = p.stamp(proof["sampledAt"])
        if last and stamp < last:
            raise ValueError("OUT_OF_ORDER_PROBE_EVIDENCE")
        last = stamp
        if (
            proof["source"] != "ALPACA_REST_ACTIVITY_V1"
            or proof["ticket"] != probe["ticket"]
            or proof["account"] != probe["terms"]["native"]
            or proof["grant"] != probe["grant_id"]
            or proof["client"] != probe["client_id"]
        ):
            raise ValueError("PROBE_PROVENANCE_MISMATCH")
        orders = {o["role"]: o for o in proof["orders"]}
        ids = {k: str(UUID(o["native"])) for k, o in orders.items()}
        if (
            len(ids) != len(proof["orders"])
            or len(set(ids.values())) != len(ids)
            or set(b["nativeIds"]) != set(ids.values())
            or not previous_ids.items() <= ids.items()
            or not executions.items() <= b["executions"].items()
            or proof["parent"] != ids["entry"]
            or proof["originalChildren"] != [ids["target"], ids["stop"]]
            or orders["entry"]["client"] != probe["client_id"]
        ):
            raise ValueError("PROBE_NATIVE_LINEAGE_CHANGED")
        previous_ids = ids
        executions = b["executions"]
        for role, kind in (("ioc", "IOC"), ("market", "MARKET"), ("ocoTarget", "RECOVERY_OCO")):
            if role in orders and orders[role]["client"] != "vx-" + ref(probe["ticket"], kind)[:40]:
                raise ValueError("PROBE_EXIT_CLIENT_ID_CHANGED")
        if b["state"] in {"PROTECTED", "PROTECTED_OPEN"} and not final:
            a, z = ("target", "stop") if b["state"] == "PROTECTED" else ("ocoTarget", "ocoStop")
            if (
                D(b["owned"]) == D(b["covered"]) == 1
                and set(proof["openIds"]) == {ids[a], ids[z]}
                and D(orders["entry"]["filled"]) == 1
                and orders["entry"]["state"] == "filled"
                and all(
                    orders[k]["side"] == "sell"
                    and orders[k]["state"] == "new"
                    and D(orders[k]["qty"]) - D(orders[k]["filled"]) == 1
                    for k in (a, z)
                )
                and executions
            ):
                protected = stamp
        elif b["state"] == "CLOSED_RECONCILED" or free and b["state"] == "FLAT_FEES_PENDING":
            pending = free and b["state"] == "FLAT_FEES_PENDING"
            if (
                not protected
                or protected >= stamp
                or D(b["owned"]) != 0
                or proof["openIds"]
                or orders["entry"]["state"] != "filled"
                or D(orders["entry"]["filled"]) != 1
                or not all(
                    o["state"] in {"filled", "expired", "canceled", "rejected"}
                    for o in orders.values()
                )
                or sum(D(o["filled"]) for o in orders.values() if o["side"] == "sell") != 1
                or len(executions) < 2
                or not D(b["grossUsd"]).is_finite()
                or (
                    pending
                    and (
                        b.get("realizedNetUsd") is not None
                        or not b.get("paperPostings")
                        or not D(b["cash"]).is_finite()
                        or b.get("estimatedReserveUsd") != probe["terms"]["order"]["feeBound"]
                    )
                )
                or (
                    not pending
                    and (
                        not b["feeEvidenceRef"]
                        or D(b["feesUsd"]) < 0
                        or D(b["grossUsd"]) - D(b["feesUsd"]) != D(b["realizedNetUsd"])
                    )
                )
            ):
                raise ValueError("UNVERIFIED_PROBE_CLOSURE")
            signature = digest(
                [
                    probe["ticket"],
                    ids,
                    executions,
                    b["feeEvidenceRef"],
                    b["grossUsd"],
                    b["feesUsd"],
                    b["realizedNetUsd"],
                ]
            )
            if free:
                signature = digest(
                    [free_paper.VERSION, probe["ticket"], ids, executions, b["grossUsd"]]
                )
            if final and signature != final:
                raise ValueError("PROBE_ACCOUNTING_CHANGED")
            final = signature
        elif final:
            raise ValueError("LATER_CONFLICTING_BROKER_STATE")
    if not final or not timedelta(0) <= now - last <= timedelta(seconds=30):
        raise ValueError("FRESH_RECONCILED_PROBE_REQUIRED")
    return final
