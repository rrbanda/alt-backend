"""AR-002/003: deterministic multi-session Paper worker, independent of UI and Hermes."""

from contextvars import ContextVar
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import httpx
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from app.brokers import momentum_session as broker
from app.brokers.alpaca_paper import stamp
from app.config import settings
from app.database import async_session_factory
from app.models.momentum_worker import MomentumObservation
from app.models.momentum_worker import MomentumRunPosition as Position
from app.models.momentum_worker import MomentumWrite as Write
from app.research import alt_mom as m
from app.research.decisions import digest
from app.services import bracket_certification as cert
from app.services import strategy_catalog as catalog
from app.services.momentum_incident import latch
from app.services.momentum_lifecycle import next_step
from app.services.strategy_catalog import EXECUTION_GATE_MODES
from app.services.ticket_service import locked_gate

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


async def history(db, ident):
    return {
        x.id: x.command
        for x in (await db.scalars(select(Write).where(Write.position_id == ident))).all()
    }


# A portable dispatch process installs its additional ledger/lease predicate
# before starting the original worker. Original #34 installations are unchanged.
portable_fence = ContextVar("portable_fence", default=None)


async def cycle(
    ident,
    *,
    sessions=async_session_factory,
    transport=broker,
    clock=lambda: datetime.now(UTC),
):
    if settings.TRADING_MODE != "PAPER" or settings.ENVIRONMENT not in {"test", "paper"}:
        raise ValueError("PAPER_REQUIRED")
    async with sessions() as db:
        row = await db.get(Position, ident)
        if not row or row.scope != settings.gate_scope or row.state == "ENTRY_SKIPPED":
            return
        if row.terms["plan"]["groupMode"] not in {
            v["bracket_profile"] for v in catalog.execution_registry().values()
        } | {cert.VALIDATION}:
            raise ValueError("STANDING_RANKED_AUTHORITY_REQUIRED")
        if row.state == "CLOSED":
            from app.services.momentum_pnl import reconcile_closed

            async with sessions.begin() as ledger:
                closed = await ledger.get(Position, ident, with_for_update=True)
                await reconcile_closed(ledger, closed)
            return
        p = decode(row.terms["plan"])
        _registered_brackets = frozenset(
            v["bracket_profile"] for v in catalog.execution_registry().values()
        )
        validation = p["groupMode"] == cert.VALIDATION
        standing = p["groupMode"] in _registered_brackets | {cert.VALIDATION}
        if standing:
            from app.services import standing_swing

            standing_swing.worker_binding(p["account"])
        seen = await history(db, ident)
        if validation and seen:
            anchor = await db.scalar(
                text("select at from validation_once_attempts where ref=:r"), {"r": ident}
            )
            if anchor is None:
                raise ValueError("VALIDATION_ATTEMPT_NOT_COMMITTED")
            p["cancelAt"] = anchor + timedelta(seconds=120)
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

        async def allowed(db, current, kind, snap=None, *, check_book=None):
            if validation:
                from app.services.one_shot_validation import check_write

                return await check_write(
                    db, current.terms["plan"], cmd, clock(), check_book, seen, snap
                )
            if snap is not None and p.get("automation"):
                return await standing_swing.permitted(db, current, kind, clock(), snap=snap)
            return await standing_swing.permitted(db, current, kind, clock())

        async def pilot_book(snap=None):
            from app.services.auto_ranked_pilot import corroborate
            from app.services.validation_book import account_sample

            if snap is None:
                snap = await account_sample(p["account"])
            return await corroborate(
                sessions,
                row.scope,
                row.account_id,
                p["account"],
                snap,
                clock,
                hold=p.get("historicalReservation"),
                legacy=p.get("legacyCommissioning"),
                own=ident,
            )

        async def inspect(claims):
            now = clock()
            from app.brokers.momentum_updates import updates

            gen = updates.generation
            book = await transport.sample(p, claims, now)
            if standing or (
                transport is broker and p["groupMode"] in (cert.BRACKETS | _registered_brackets)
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
            _lifecycle = (
                catalog.execution_registry()
                .get(p.get("version"), {})
                .get("lifecycle_fn", next_step)
            )
            return _lifecycle(p, book, claims, clock()), book

        (state, cmd), book = await inspect(seen)
        claim_book = (
            await pilot_book()
            if (p.get("automation") or validation) and cmd and cmd["kind"] == "ENTRY"
            else None
        )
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
                    exitExecutionAt=max(
                        (
                            stamp(f["transaction_time"])
                            for f in fills.values()
                            if f["side"] == "sell"
                        ),
                        default=None,
                    ).isoformat()
                    if any(f["side"] == "sell" for f in fills.values())
                    else None,
                    realizedGrossUsd=str(
                        sum(
                            D(str(f["price"]))
                            * D(str(f["qty"]))
                            * (1 if f["side"] == "sell" else -1)
                            for f in fills.values()
                        )
                    ),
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
                await latch(ctx, "MOM_" + state, sessions)
                return
            if not cmd:
                return
            if p["groupMode"] in EXECUTION_GATE_MODES and gate != "OPEN":
                return
            if (not standing and cmd["kind"] == "ENTRY" and gate != "OPEN") or not await allowed(
                db, current, cmd["kind"], claim_book, check_book=book
            ):
                await latch(ctx, "MOM_AUTHORITY_REQUIRED", sessions)
                return
            durable = dict(cmd)
            if cmd.get("purpose") == "GROW":
                durable["resizeUntil"] = min(
                    clock() + timedelta(seconds=p["resizeSeconds"]),
                    m.exit_window(clock().astimezone(m.ET).date())[1],
                ).isoformat()
            if guard := portable_fence.get():
                await guard(db, cmd["kind"] == "ENTRY")
            inserted = await db.scalar(
                insert(Write)
                .values(id=cmd["id"], position_id=ident, command=durable)
                .on_conflict_do_nothing()
                .returning(Write.id)
            )
            if not inserted:
                return
            if validation and cmd["kind"] == "ENTRY":
                await db.execute(
                    text("""insert into validation_once_attempts(ref,client)
                    values(:r,:c)"""),
                    dict(r=ident, c=cmd["id"]),
                )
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
                if p.get("automation") or validation:
                    final_book = await pilot_book(final_book)
            async with sessions.begin() as db:
                if guard := portable_fence.get():
                    await guard(db, cmd["kind"] == "ENTRY")
                gate = None if standing else await locked_gate(db, row.scope, momentum_self=ident)
                current = await db.get(Position, ident, with_for_update=True)
                if final_book is not None:
                    base = await db.scalar(
                        text(
                            "select baseline from standing_sleeves where scope=:s and desk=:d and native=:n"  # noqa: E501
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
                    or not await allowed(db, current, cmd["kind"], final_book, check_book=fresh)
                    or (not standing and cmd["kind"] == "ENTRY" and gate != "OPEN")
                    or (p["groupMode"] in EXECUTION_GATE_MODES and gate != "OPEN")
                ):
                    raise ValueError("MOM_PREWRITE_AUTHORITY_CHANGED")
            # Reject a cutoff crossed while the DB authorization check ran.
            if (
                (p.get("automation") or validation)
                and cmd["kind"] == "ENTRY"
                and (
                    not final_book
                    or not timedelta(0) <= clock() - final_book["start"] <= timedelta(seconds=5)
                )
            ):
                raise ValueError("PILOT_FRESH_HANDOFF_BOOK_REQUIRED")
            if (
                catalog.execution_registry()
                .get(p.get("version"), {})
                .get("lifecycle_fn", next_step)(p, fresh, seen, clock())[1]
                != cmd
            ):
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
        SQLAlchemyError,
    ):
        # Record before the first recovery DB call, including when Postgres is down.
        await latch(ctx, "MOM_BROKER_STATE_UNKNOWN", sessions)
        async with sessions.begin() as db:
            current = await db.get(Position, ident, with_for_update=True)
            current.state = "RECONCILE"
