"""AR-004 / BT3: reconcile long-only cash books before handing capacity to the issuer.

Internal, reviewed provider inputs only. The actual reservation mutex and desk
order deductions remain in funded_issuer.issue. Never use this as an HTTP input.
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from decimal import localcontext
from hashlib import sha256

from sqlalchemy import select

from app.config import settings
from app.models.account import Account
from app.models.book_snapshot import BookSnapshot
from app.models.mandate import Mandate
from app.models.risk import RiskSnapshot
from app.services.funding_evidence import Movement, cash_tieout


@dataclass(frozen=True)
class Line:
    ref: str  # position or external commitment; never a desk reservation
    sector: str
    gross: D  # USD market value, or maximum outstanding buy notional
    heat: D  # risk-policy valuation of existing exposure
    fees: D = D(0)  # maximum additional cash charge on an external buy


@dataclass(frozen=True)
class Book:
    account: str
    snapshot: str
    source_ref: str
    at: datetime
    equity: D
    cash: D
    holdings: tuple[Line, ...]
    external_buys: tuple[Line, ...]
    complete_and_reconciled: bool


@dataclass(frozen=True)
class CashProof:
    account: str
    opening: D
    at: datetime
    baseline_ref: str
    coverage_ref: str
    movements: tuple[Movement, ...]
    complete: bool
    opening_fully_settled: bool


def nonnegative(x):
    return (
        isinstance(x, D)
        and x.is_finite()
        and x >= 0
        and x.adjusted() < 20
        and x.as_tuple().exponent >= -18
    )


async def prepare_snapshot(
    db,
    user,
    *,
    account_id,
    mandate_id,
    books,
    cash_proof: CashProof,
    policy_ref,
    risk_fraction,
    sector_caps,
    heat_cap,
):
    """Build an unpersisted candidate. No commit, external I/O or grant of authority."""
    mandate = await db.scalar(
        select(Mandate)
        .where(Mandate.scope == user.scope)
        .order_by(Mandate.revision.desc())
        .limit(1)
    )
    if not mandate or mandate.id != mandate_id or not mandate.desk_terms or not policy_ref:
        raise ValueError("CURRENT_MANDATE_AND_POLICY_REQUIRED")
    members = mandate.desk_terms.get("accountIds", [])
    if (
        len(members) != len(set(members))
        or account_id not in members
        or len(books) != len(members)
        or {b.account for b in books} != set(members)
        or cash_proof.account != account_id
    ):
        raise ValueError("HOUSEHOLD_COVERAGE_MISMATCH")
    reserve = D(mandate.desk_terms["cashReserveUsd"])
    if (
        not nonnegative(reserve)
        or not nonnegative(heat_cap)
        or not 0 < heat_cap <= 1
        or not nonnegative(risk_fraction)
        or not 0 < risk_fraction <= D(".0075")
        or not sector_caps
        or any(
            not k.strip() or not nonnegative(v) or not 0 < v <= 1 for k, v in sector_caps.items()
        )
    ):
        raise ValueError("INVALID_RISK_RELEASE_INPUTS")
    now = datetime.now(UTC)
    held = dict.fromkeys(sector_caps, D(0))
    pending = held.copy()
    equity = heat = gross = D(0)
    settled = funded_equity = None
    refs = [
        user.scope,
        account_id,
        mandate.id,
        policy_ref,
        cash_proof.baseline_ref,
        cash_proof.coverage_ref,
    ]
    with localcontext() as ctx:
        ctx.prec = 90
        for b in sorted(books, key=lambda b: b.account):
            acct = await db.get(Account, b.account)
            latest = await db.scalar(
                select(BookSnapshot)
                .where(
                    BookSnapshot.scope == user.scope,
                    BookSnapshot.account_id == b.account,
                    BookSnapshot.superseded_by.is_(None),
                )
                .order_by(BookSnapshot.effective_utc.desc(), BookSnapshot.id.desc())
                .limit(1)
            )
            if (
                not acct
                or acct.scope != user.scope
                or acct.disconnected_at
                or acct.sync_status != "SYNCED"
                or b.complete_and_reconciled is not True
                or not latest
                or latest.id != b.snapshot
                or not latest.matched
                or latest.snapshot_type != "FULL"
                or latest.control_total != b.equity
                or not b.source_ref
                or latest.source_id != b.source_ref
                or latest.as_of_utc != b.at
                or b.at.utcoffset() is None
                or not timedelta(0) <= now - b.at <= timedelta(seconds=60)
            ):
                raise ValueError("CURRENT_RECONCILED_HOUSEHOLD_BOOK_REQUIRED")
            if not nonnegative(b.equity) or not nonnegative(b.cash):
                raise ValueError("LONG_ONLY_CASH_BOOK_REQUIRED")
            refs.extend([b.snapshot, b.source_ref])
            seen = set()
            for external, lines in ((False, b.holdings), (True, b.external_buys)):
                for line in lines:
                    if (
                        not line.ref
                        or line.ref in seen
                        or line.sector not in sector_caps
                        or not all(nonnegative(x) for x in (line.gross, line.fees, line.heat))
                        or line.gross == 0
                        or (not external and line.fees != 0)
                    ):
                        raise ValueError("UNRECONCILED_HOUSEHOLD_LINE")
                    seen.add(line.ref)
                    (pending if external else held)[line.sector] += line.gross
                    heat += line.heat
                    if b.account == account_id:
                        gross += line.gross
            if b.cash + sum((x.gross for x in b.holdings), D(0)) != b.equity:
                raise ValueError("ACCOUNT_EQUITY_TIEOUT_FAILED")
            equity += b.equity
            if b.account == account_id:
                if acct.type != "TAXABLE" or not acct.broker_account_ref:
                    raise ValueError("FUNDED_TAXABLE_ACCOUNT_REQUIRED")
                funded_equity = b.equity
                cash = cash_tieout(
                    account=b.account,
                    opening=cash_proof.opening,
                    baseline_at=cash_proof.at,
                    observed_at=b.at,
                    observed_cash=b.cash,
                    movements=cash_proof.movements,
                    baseline_ref=cash_proof.baseline_ref,
                    coverage_ref=cash_proof.coverage_ref,
                    all_movements_reconciled=cash_proof.complete,
                    no_opening_unsettled=cash_proof.opening_fully_settled,
                )
                # Conservatively protect the entire mandate reserve in the funded
                # account. Broker cash is gross of the separately evidenced buys.
                settled = max(
                    D(0), cash - reserve - sum((x.gross + x.fees for x in b.external_buys), D(0))
                )

        def encode(d):
            return json.dumps({k: format(v, "f") for k, v in d.items()}, sort_keys=True)

        values = dict(
            scope=user.scope,
            funded_account_id=account_id,
            settled_cash_usd=settled,
            gross_exposure_usd=gross,
            equity_usd=funded_equity,
            household_equity_usd=equity,
            remaining_heat_usd=max(D(0), equity * heat_cap - heat),
            risk_fraction=risk_fraction,
            sector_caps=encode(sector_caps),
            existing_sector_usd=encode(held),
            pending_reserves=encode(pending),
            as_of_utc=min(b.at for b in books),
        )
        receipt = sha256(
            json.dumps([refs, values], sort_keys=True, default=str).encode()
        ).hexdigest()
        return RiskSnapshot(id=receipt, funding_evidence_ref=receipt, **values)


async def stage_test_snapshot(db, user, **inputs):
    """Exercise the exact issuer contract in a migrated local deployment only."""
    if (
        settings.ENVIRONMENT != "test"
        or settings.TRADING_MODE != "PAPER"
        or user.scope != settings.gate_scope
    ):
        raise ValueError("FUNDING_SOURCE_RELEASE_REQUIRED")
    snapshot = await prepare_snapshot(db, user, **inputs)
    db.add(snapshot)
    await db.flush()
    return snapshot
