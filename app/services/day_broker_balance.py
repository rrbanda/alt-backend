"""AR-002/004: native paper cash capacity; portfolio risk remains independently bound."""

import json
from datetime import timedelta
from decimal import Decimal as D, localcontext
from types import SimpleNamespace
from sqlalchemy import select
from app.brokers import alpaca_paper as paper
from app.models.book_snapshot import BookSnapshot
from app.models.holding import Holding
from app.models.mandate import Mandate
from app.models.risk import RiskSnapshot
from app.services import paper_balance


async def native_inputs(db, acct, h, obs, now):
    if not now - timedelta(seconds=10) <= obs["start"] <= obs["end"] <= now or obs["orders"]:
        raise ValueError("DAY_ACCOUNT_SAMPLE_STALE_OR_ORDERS_OPEN")
    native = obs["account"]
    desk, scope = acct.id, acct.scope
    book = await db.scalar(
        select(BookSnapshot)
        .where(
            BookSnapshot.account_id == desk,
            BookSnapshot.scope == scope,
            BookSnapshot.superseded_by.is_(None),
        )
        .order_by(BookSnapshot.effective_utc.desc(), BookSnapshot.id.desc())
        .limit(1)
    )
    risk = await db.scalar(
        select(RiskSnapshot)
        .where(RiskSnapshot.scope == scope, RiskSnapshot.funded_account_id == desk)
        .order_by(RiskSnapshot.as_of_utc.desc(), RiskSnapshot.id.desc())
        .limit(1)
    )
    mandate = await db.scalar(
        select(Mandate).where(Mandate.scope == scope).order_by(Mandate.revision.desc()).limit(1)
    )
    if (
        not book
        or not book.matched
        or book.snapshot_type != "FULL"
        or not risk
        or not mandate
        or not mandate.confirmed_at
        or not mandate.confirmed_by
        or min(book.as_of_utc, risk.as_of_utc) < now - timedelta(seconds=60)
        or max(book.as_of_utc, risk.as_of_utc) > now
    ):
        raise ValueError("CURRENT_BOOK_RISK_AND_MANDATE_REQUIRED")
    terms = mandate.desk_terms or {}
    if desk not in terms.get("accountIds", []):
        raise ValueError("DAY_ACCOUNT_OUTSIDE_MANDATE")
    instrument = (terms.get("dayInstrumentTerms") or {}).get(h["instrumentId"], {})
    if not all(instrument.get(k) for k in ("sector", "sectorRef", "feeRef", "feeUsd")):
        raise ValueError("DAY_SECTOR_AND_FEE_EVIDENCE_REQUIRED")
    with localcontext() as ctx:
        ctx.prec = 90
        fee = D(paper.amount(instrument["feeUsd"]))
        reserve = D(paper.amount(terms["cashReserveUsd"]))
        available = paper_balance.capacity(native, reserve)
        if fee <= 0 or available <= fee:
            raise ValueError("INSUFFICIENT_PAPER_BALANCE")
        equity = D(paper.amount(native["equity"]))
        held = obs["positions"]
        if any(p["side"] != "long" or p["asset_id"] == h["instrumentId"] for p in held):
            raise ValueError("DAY_POSITION_CONFLICT")
        positions = {p["asset_id"]: D(paper.amount(p["qty"])) for p in held}
        rows = (
            await db.execute(
                select(Holding.instrument_id, Holding.quantity).where(
                    Holding.scope == scope,
                    Holding.account_id == desk,
                    Holding.source_id == book.id,
                    Holding.as_of_utc == book.as_of_utc,
                )
            )
        ).all()
        gross = sum(D(paper.amount(p["market_value"])) for p in held)
        if (
            len(positions) != len(held)
            or len(rows) != len(dict(rows))
            or positions != dict(rows)
            or risk.gross_exposure_usd != gross
            or risk.equity_usd != equity
            or book.control_total != equity
            or abs(D(native["cash"]) + gross - equity) > D(".005")
        ):
            raise ValueError("DAY_NATIVE_BOOK_MISMATCH")
        funding = dict(
            basis=paper_balance.DAY_POLICY,
            settlement="UNKNOWN",
            account=obs["native"],
            riskId=risk.id,
            bookId=book.id,
            mandateRevision=mandate.revision,
            cashUsd=str(native["cash"]),
            buyingPowerUsd=str(native["buying_power"]),
            reserveUsd=str(reserve),
            capacityUsd=str(available),
            feeUsd=str(fee),
            inventory={k: format(v, "f") for k, v in positions.items()},
            observedAt=obs["end"].isoformat(),
        )
    at = min(risk.as_of_utc, book.as_of_utc)
    return (
        SimpleNamespace(at=at, equity=equity),
        risk,
        dict(
            paperFunding=funding,
            **{k: instrument[k] for k in ("sector", "sectorRef", "feeRef", "feeUsd")},
        ),
        dict(sectorCaps=json.loads(risk.sector_caps)),
        min(obs["end"] + timedelta(seconds=10), at + timedelta(seconds=60)),
    )
