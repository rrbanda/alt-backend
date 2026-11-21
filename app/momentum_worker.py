"""AR-002/003: deterministic multi-session Paper worker, independent of UI and Hermes."""

import argparse
import asyncio
import json
import logging
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert

from app.auth import User
from app.brokers import momentum_session as broker
from app.config import settings
from app.database import async_session_factory
from app.models.account import Account
from app.models.momentum_worker import MomentumObservation
from app.models.momentum_worker import MomentumRunPosition as Position
from app.models.momentum_worker import MomentumWrite as Write
from app.models.strategy import ActivationRun, DeskScan, StrategyActivation
from app.research import alt_mom as m
from app.research.decisions import digest
from app.services import bracket_certification as cert
from app.services.momentum_lifecycle import next_step
from app.services.postfill_engine import incident
from app.services.ticket_service import locked_gate

VERSION = "ALT-MOM-01.1.0.0"
# Independent release of both the research study and actual native order procedure.
RELEASES = {}


def decode(p):
    return (
        p
        | {
            k: datetime.fromisoformat(p[k])
            for k in ("entryAt", "entryDeadline", "cancelAt", "approvedFrom", "expires")
        }
        | dict(session15=date.fromisoformat(p["session15"]))
    )


async def authorized(db, row):
    t = row.terms
    if t["plan"].get("groupMode") in cert.BRACKETS:
        return False  # Brackets require permitted_plan() and a ranked grant.
    keys = t["permit"]
    plan = t["plan"]
    a = await db.get(StrategyActivation, plan["activation"])
    acct = await db.get(Account, row.account_id)
    release = RELEASES.get((row.scope, plan["account"], plan["groupMode"]))
    if not (
        release
        and a
        and a.active
        and a.version == VERSION
        and a.revision == plan["revision"]
        and a.actor == settings.OWNER_SUBJECT
        and a.account_id == row.account_id
        and a.scope == row.scope
        and acct
        and acct.broker_account_ref == plan["account"]
        and not acct.disconnected_at
        and acct.sync_status == "SYNCED"
        and release == plan["release"]
        and row.scope == settings.gate_scope
        and plan["id"] == row.id
    ):
        return False
    pubs = [settings.STRATEGY_GRANT_PUBLIC_KEY, settings.PAPER_DAY_REVIEW_PUBLIC_KEY]
    try:
        if not all(pubs) or bytes.fromhex(pubs[0]) == bytes.fromhex(pubs[1]):
            return False
        for role, key in zip(("owner", "reviewer"), pubs, strict=True):
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(key)).verify(
                bytes.fromhex(keys[role]),
                rfc8785.dumps(["ALT_MOM_MULTISESSION_PAPER_V1", role, plan]),
            )
    except (KeyError, TypeError, InvalidSignature, ValueError):
        return False
    return True


async def stage(
    db,
    user,
    *,
    account,
    run_id,
    batch,
    at,
    quotes,
    book,
    regime_confirmed,
    native_account,
    capability,
    release,
    cash_reserve,
    other_reserved,
    permits,
    resize_seconds=None,
):
    """Trusted opening underwriter only. Calculate every allocation in the published rank order.
    Permits sign exact plans; no ticker, quantity, replacement price or ledger supplied by UI."""
    if (
        settings.TRADING_MODE != "PAPER"
        or user.scope != settings.gate_scope
        or settings.ENVIRONMENT not in {"paper", "test"}
    ):
        raise ValueError("PAPER_REQUIRED")
    if await locked_gate(db, user.scope) != "OPEN":
        raise ValueError("TRADING_GATE_CLOSED")
    run = await db.get(ActivationRun, run_id)
    if not run or run.version != VERSION:
        raise ValueError("MOM_PUBLISHED_RUN_REQUIRED")
    act = await db.get(StrategyActivation, run.activation_id, with_for_update=True)
    if (
        not act
        or act.scope != user.scope
        or act.actor != user.id
        or act.account_id != account
        or act.revision != run.revision
        or not act.active
        or act.mode != "PAPER"
    ):
        raise ValueError("MOM_ACCOUNT_SELECTION_CHANGED")
    published = await db.get(DeskScan, run.scan_id)
    scan = m.scan(batch)
    if (
        not published
        or published.scope != user.scope
        or published.mode != "PAPER"
        or published.session != batch.session
        or [r["signalId"] for r in published.selections] != [r["signalId"] for r in scan["ranked"]]
    ):
        raise ValueError("MOM_RANK_OR_SESSION_CHANGED")
    allocation = m.allocate(batch, at, quotes, book, regime_confirmed=regime_confirmed)
    q = {r.assetId: r for r in quotes}
    ids = []
    if capability not in {"AGGREGATE", "PER_FILL"} or (
        capability == "AGGREGATE" and (type(resize_seconds) is not int or resize_seconds <= 0)
    ):
        raise ValueError("MOM_CAPABILITY_UNKNOWN")
    today = m.schedule(batch.session, at.date())
    if any(not v.is_finite() or v < 0 for v in (cash_reserve, other_reserved)):
        raise ValueError("INVALID_CASH_RESERVES")
    for decision in allocation["decisions"]:
        if decision["state"] != "MODELED_ENTRY_PLAN":
            continue
        sid = decision["signalId"]
        ident = digest([user.scope, account, VERSION, sid])
        p = dict(
            scope=user.scope,
            id=ident,
            account=native_account,
            desk=account,
            asset=decision["assetId"],
            symbol=decision["ticker"],
            units=decision["units"],
            limit=decision["limitUsd"],
            stop=decision["stopUsd"],
            target=decision["targetUsd"],
            tick=str(q[decision["assetId"]].tick),
            feeBoundUsd=decision["feeBoundUsd"],
            quoteFeed="iex",
            session15=scan["session15"],
            activation=act.id,
            revision=run.revision,
            run=run_id,
            signal=sid,
            allocation=allocation["openingDigest"],
            entryAt=at.isoformat(),
            entryDeadline=min(q[decision["assetId"]].validUntil, at.replace(second=59)).isoformat(),
            cancelAt=decision["cancelAt"],
            cashReserveUsd=str(cash_reserve),
            otherReservedUsd=str(other_reserved),
            openingEquity=str(book.equity),
            occupiedAssets=sorted(book.occupiedAssets),
            release=release,
            groupMode=capability,
            resizeSeconds=resize_seconds,
            approvedFrom=at.isoformat(),
            expires=today[date.fromisoformat(scan["session15"])].isoformat(),
        )
        pos = Position(
            id=ident,
            scope=user.scope,
            account_id=account,
            terms=dict(plan=p, permit=permits[sid]),
            state="AUTHORIZED",
        )
        if not await authorized(db, pos):
            raise ValueError("MOM_AUTHORITY_REQUIRED")
        await db.execute(
            insert(Position)
            .values(
                id=pos.id,
                scope=pos.scope,
                account_id=pos.account_id,
                terms=pos.terms,
                state=pos.state,
            )
            .on_conflict_do_nothing()
        )
        if (await db.get(Position, ident)).terms != pos.terms:
            raise ValueError("MOM_PLAN_CHANGED")
        ids.append(ident)
    return ids


async def history(db, ident):
    return {
        x.id: x.command
        for x in (await db.scalars(select(Write).where(Write.position_id == ident))).all()
    }


async def cycle(
    ident,
    *,
    sessions=async_session_factory,
    transport=broker,
    verify=authorized,
    clock=lambda: datetime.now(UTC),
):
    if settings.TRADING_MODE != "PAPER" or settings.ENVIRONMENT not in {"test", "paper"}:
        raise ValueError("PAPER_REQUIRED")
    async with sessions() as db:
        row = await db.get(Position, ident)
        if not row or row.scope != settings.gate_scope or row.state == "ENTRY_SKIPPED":
            return
        if row.state == "CLOSED":
            from app.services.momentum_pnl import reconcile_closed

            async with sessions.begin() as ledger:
                closed = await ledger.get(Position, ident, with_for_update=True)
                await reconcile_closed(ledger, closed)
            return
        p = decode(row.terms["plan"])
        standing = p["groupMode"] == cert.STANDING
        if standing:
            from app.services import standing_swing

            standing_swing.worker_binding(p["account"])
        seen = await history(db, ident)
    # No broker handoff is possible without a durable write. A missed opening
    # cannot acquire more time or strand a phantom reservation on restart.
    if standing and not seen and clock() >= p["entryDeadline"]:
        async with sessions.begin() as db:
            current = await db.get(Position, ident, with_for_update=True)
            if not await history(db, ident):
                current.state = "ENTRY_SKIPPED"
        return
    ctx = SimpleNamespace(scope=row.scope, leg_id=ident, terms=dict(deskAccount=row.account_id))
    try:

        async def allowed(db, current, kind):
            if standing:
                return await standing_swing.permitted(db, current, kind, clock())
            if "grant" in current.terms:
                from app.services.ranked_opening import permitted_plan

                return await permitted_plan(db, current, kind, clock())
            return await verify(db, current)

        async def inspect(claims):
            now = clock()
            from app.brokers.momentum_updates import updates

            gen = updates.generation
            book = await transport.sample(p, claims, now)
            if (
                standing
                or p["groupMode"] == cert.EXECUTION
                or (transport is broker and p["groupMode"] in cert.BRACKETS)
            ):
                if (
                    gen != updates.generation
                    or not updates.connected
                    or updates.native != p["account"]
                ):
                    raise ValueError("TRADE_STREAM_RECONCILIATION_REQUIRED")
                book["streamGeneration"] = gen
            # Read the most recent prospective earnings observation known by now.
            from app.services.momentum_calendar import earnings_due

            if transport is broker:
                try:
                    book["earningsDue"] = earnings_due(p["symbol"], now, entry=not claims)
                except ValueError:
                    book["earningsUnknown"] = True
            return next_step(p, book, claims, clock()), book

        (state, cmd), book = await inspect(seen)
        async with sessions.begin() as db:
            gate = None if standing else await locked_gate(db, row.scope, momentum_self=ident)
            current = await db.get(Position, ident, with_for_update=True)
            if await history(db, ident) != seen:
                return
            previous = current.observation or {}
            native = {k: v["id"] for k, v in book["orders"].items()}
            children = {
                k: sorted(leg["id"] for leg in v.get("legs") or [])
                for k, v in book["orders"].items()
                if v.get("legs")
            }
            receipts = {
                f["id"]: digest(
                    [f["order_id"], str(f["qty"]), str(f["price"]), f["transaction_time"]]
                )
                for f in book["activities"]
                if f.get("symbol") == p["symbol"]
            }
            if (
                any(native.get(k) != v for k, v in previous.get("nativeOrders", {}).items())
                or any(receipts.get(k) != v for k, v in previous.get("executions", {}).items())
                or any(children.get(k) != v for k, v in previous.get("nativeChildren", {}).items())
            ):
                raise ValueError("MOM_NATIVE_HISTORY_CHANGED")
            if len(receipts) != len(
                {
                    (f["id"], f["order_id"])
                    for f in book["activities"]
                    if f.get("symbol") == p["symbol"]
                }
            ):
                raise ValueError("MOM_CONFLICTING_FILL_ID")
            current.state = state
            current.observation = dict(
                at=clock().isoformat(),
                owned=book["owned"],
                workingIds=sorted(book["workingIds"]),
                nativeOrders=native,
                nativeChildren=children,
                streamGeneration=book.get("streamGeneration"),
                executions=receipts,
                filled=next(
                    (v["filled_qty"] for v in book["orders"].values() if v["side"] == "buy"), None
                ),
                protected=book["owned"]
                if state == "PROTECTED"
                else 0
                if not book["owned"]
                else None,
            )
            if standing:
                parent = next((v for v in book["orders"].values() if v["side"] == "buy"), None)
                current.observation["entryParent"] = (
                    {
                        k: parent[k]
                        for k in (
                            "id",
                            "client_order_id",
                            "asset_id",
                            "symbol",
                            "side",
                            "type",
                            "limit_price",
                            "qty",
                            "filled_qty",
                            "status",
                        )
                    }
                    if parent
                    else None
                )
            if state == "CLOSED":
                fills = {f["id"]: f for f in book["activities"] if f.get("symbol") == p["symbol"]}
                from decimal import Decimal as D

                current.observation = current.observation | dict(
                    realizedGrossUsd=str(
                        sum(
                            D(str(f["price"]))
                            * D(str(f["qty"]))
                            * (1 if f["side"] == "sell" else -1)
                            for f in fills.values()
                        )
                    )
                )
                from app.services.momentum_pnl import settlement

                current.observation = current.observation | settlement(
                    p, receipts, current.observation["realizedGrossUsd"]
                )
            if standing:
                from app.services.momentum_pnl import overrun, settlement

                costs = settlement(p, receipts, "0")
                await overrun(
                    db,
                    current.scope,
                    current.account_id,
                    current.id,
                    p["feeBoundUsd"],
                    costs["feesUsd"],
                    costs["feeEvidenceRef"],
                )
            receipt = dict(realizedNetUsd=None) | current.observation | dict(state=state)
            key = digest(
                [
                    ident,
                    state,
                    native,
                    children,
                    receipts,
                    book["owned"],
                    sorted(book["workingIds"]),
                    receipt.get("feeEvidenceRef"),
                ]
            )
            await db.execute(
                insert(MomentumObservation)
                .values(id=key, position_id=ident, receipt=receipt)
                .on_conflict_do_nothing()
            )
            if state in {
                "EXIT_PENDING",
                "RESIZE_PENDING",
                "AUTHORITY_EXPIRED",
                "RECONCILE_ELECTED_EXIT",
                "EARNINGS_EVIDENCE_UNKNOWN",
                "BRACKET_PARTIAL_UNPROTECTED",
                "BRACKET_CONTINGENCY_UNKNOWN",
            }:
                await incident(db, ctx, "MOM_" + state)
            if not cmd:
                return
            if p["groupMode"] == cert.EXECUTION and gate != "OPEN":
                return
            if (not standing and cmd["kind"] == "ENTRY" and gate != "OPEN") or not await allowed(
                db, current, cmd["kind"]
            ):
                await incident(db, ctx, "MOM_AUTHORITY_REQUIRED")
                return
            durable = dict(cmd)
            if cmd.get("purpose") == "GROW":
                durable["resizeUntil"] = min(
                    clock() + timedelta(seconds=p["resizeSeconds"]),
                    m.exit_window(clock().astimezone(m.ET).date())[1],
                ).isoformat()
            inserted = await db.scalar(
                insert(Write)
                .values(id=cmd["id"], position_id=ident, command=durable)
                .on_conflict_do_nothing()
                .returning(Write.id)
            )
            if not inserted:
                return
            current.state = "DISPATCH_UNKNOWN"

        async def prewrite():
            (_, again), fresh = await inspect(seen)
            if again != cmd:
                raise ValueError("MOM_PREWRITE_CHANGED")
            from app.services import free_paper

            final_book = None
            if (
                standing
                and cmd["kind"] == "ENTRY"
                and p["underwriting"].get("feePolicy") == free_paper.VERSION
            ):
                from app.services.validation_book import account_sample

                final_book = await account_sample(p["account"])
            async with sessions.begin() as db:
                gate = None if standing else await locked_gate(db, row.scope, momentum_self=ident)
                current = await db.get(Position, ident, with_for_update=True)
                if final_book is not None:
                    base = await db.scalar(
                        text(
                            "select baseline from standing_sleeves where scope=:s and desk=:d and native=:n"
                        ),
                        dict(s=row.scope, d=row.account_id, n=p["account"]),
                    )
                    live = (
                        await db.scalars(
                            select(Position).where(
                                Position.scope == row.scope,
                                Position.account_id == row.account_id,
                                Position.state.not_in(["CLOSED", "ENTRY_SKIPPED"]),
                            )
                        )
                    ).all()
                    if (
                        not base
                        or not timedelta(0) <= clock() - final_book["at"] <= timedelta(seconds=5)
                        or free_paper.handoff_exposure(
                            [x.terms["plan"] for x in live], final_book, base["externalAssets"]
                        )
                        > min(8750, free_paper.D(p["entryAggregateCapUsd"]))
                    ):
                        raise ValueError("AGGREGATE_HANDOFF_BLOCKED")
                if (
                    await history(db, ident) != seen | {cmd["id"]: durable}
                    or not await allowed(db, current, cmd["kind"])
                    or (not standing and cmd["kind"] == "ENTRY" and gate != "OPEN")
                    or (p["groupMode"] == cert.EXECUTION and gate != "OPEN")
                ):
                    raise ValueError("MOM_PREWRITE_AUTHORITY_CHANGED")
            # Reject a cutoff crossed while the DB authorization check ran.
            if next_step(p, fresh, seen, clock())[1] != cmd:
                raise ValueError("MOM_WINDOW_ENDED")
            if "streamGeneration" in fresh:
                from app.brokers.momentum_updates import updates

                if (
                    not updates.connected
                    or updates.native != p["account"]
                    or updates.generation != fresh["streamGeneration"]
                ):
                    raise ValueError("TRADE_STREAM_RECONCILIATION_REQUIRED")

        if standing:
            await standing_swing.fenced_send(
                sessions.kw["bind"], row.scope, lambda: transport.send(p, cmd, prewrite)
            )
        else:
            await transport.send(p, cmd, prewrite)
    except (
        KeyError,
        ValueError,
        TypeError,
        ArithmeticError,
        HTTPException,
        httpx.HTTPError,
        TimeoutError,
    ):
        async with sessions.begin() as db:
            current = await db.get(Position, ident, with_for_update=True)
            current.state = "RECONCILE"
            await incident(db, ctx, "MOM_BROKER_STATE_UNKNOWN")


async def run(once):
    from app.brokers import postfill
    from app.services import momentum_morning
    from app.services.momentum_pnl import FINAL_FEES

    postfill.enabled()
    while True:
        try:
            await momentum_morning.one()
        except (KeyError, ValueError, TypeError, HTTPException, OSError, ArithmeticError) as exc:
            logging.error("Momentum opening unavailable: %s", type(exc).__name__)
        async with async_session_factory() as db:
            ids = (
                await db.scalars(
                    select(Position.id)
                    .where(
                        Position.scope == settings.gate_scope,
                        Position.terms["plan"]["groupMode"].as_string() != cert.STANDING,
                        Position.state.not_in(["CLOSED", "ENTRY_SKIPPED"]),
                    )
                    .order_by(
                        Position.terms["plan"]["entryAt"].as_string(),
                        Position.terms["plan"]["rank"].as_integer(),
                        Position.id,
                    )
                )
            ).all()
        for ident in ids:
            await cycle(ident)
        for ident in {key[3] for key in FINAL_FEES if key[0] == settings.gate_scope} - set(ids):
            from app.services.momentum_pnl import reconcile_closed

            async with async_session_factory.begin() as ledger:
                closed = await ledger.get(Position, ident, with_for_update=True)
                if closed and closed.scope == settings.gate_scope:
                    await reconcile_closed(ledger, closed)
        if once:
            return
        from app.brokers.momentum_updates import existing_stream_account, updates

        if settings.INSTALLATION_ID.startswith("momentum-native-") or existing_stream_account():
            await updates.wait(settings.POSTFILL_POLL_SECONDS)
        else:
            await asyncio.sleep(settings.POSTFILL_POLL_SECONDS)


async def admit_inbox():
    """Poll the isolated issuer's atomic, owner-only session artifact during 09:45.
    Reading again after restart replays stable plan IDs. No HTTP writer."""
    from decimal import Decimal

    from app.services.momentum_archive import Archive
    from scripts.day_account_producer import private_read

    now = datetime.now(UTC).astimezone(m.ET)
    if (
        not settings.MOMENTUM_OPENING_INBOX
        or not settings.ALT_MOM_SCAN_ARCHIVE
        or (now.hour, now.minute) != (9, 45)
        or not RELEASES
    ):
        return
    path = Path(settings.MOMENTUM_OPENING_INBOX) / (str(now.date()) + ".json")
    if not path.exists():
        return
    packet = json.loads(private_read(path))
    prior = max(
        d for d in m.schedule(now.date() - timedelta(days=12), now.date()) if d < now.date()
    )
    with (Path(settings.ALT_MOM_SCAN_ARCHIVE) / (str(prior) + ".json")).open("rb") as f:
        raw = f.read(128 * 1024 * 1024 + 1)
    if len(raw) > 128 * 1024 * 1024:
        raise ValueError("ARCHIVE_TOO_LARGE")
    archive = Archive.model_validate_json(raw)
    if archive.evidenceClass != "PROVIDER_ARCHIVE" or archive.batch.session != prior:
        raise ValueError("INVALID_NATIVE_SOURCE")
    if type(packet["regimeConfirmed"]) is not bool:
        raise ValueError("REGIME_UNKNOWN")
    user = User(settings.OWNER_SUBJECT, None, settings.gate_scope)
    async with async_session_factory.begin() as db:
        await stage(
            db,
            user,
            account=packet["desk"],
            run_id=packet["runId"],
            batch=archive.batch,
            at=now.replace(second=0, microsecond=0),
            quotes=tuple(m.OpeningQuote.model_validate(q) for q in packet["quotes"]),
            book=m.OpeningBook.model_validate(packet["book"]),
            regime_confirmed=packet["regimeConfirmed"],
            native_account=packet["account"],
            capability=packet["capability"],
            release=packet["release"],
            cash_reserve=Decimal(packet["cashReserveUsd"]),
            other_reserved=Decimal(packet["otherReservedUsd"]),
            permits=packet["permits"],
            resize_seconds=packet.get("resizeSeconds"),
        )


if __name__ == "__main__":
    opts = argparse.ArgumentParser()
    opts.add_argument("--once", action="store_true")

    async def main(once):
        from app.services.momentum_risk import monitor

        if once:
            await run(True)
        else:
            tasks = [run(False), monitor()]
            from app.brokers.momentum_updates import existing_stream_account, listen

            if settings.INSTALLATION_ID.startswith("momentum-native-") or existing_stream_account():
                tasks.append(listen())
            await asyncio.gather(*tasks)

    asyncio.run(main(opts.parse_args().once))
