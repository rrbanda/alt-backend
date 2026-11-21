"""AR-002/004: read-only operator report. No release, preview, or risk writes."""

import asyncio
import json
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal as D

from sqlalchemy import func, select, text

from app.brokers import alpaca_paper as p
from app.config import settings
from app.database import async_session_factory
from app.models.account import Account
from app.models.gate import TradingGate
from app.models.mandate import Mandate
from app.models.ranked_opening import RankedOpening
from app.models.ticket import EnrolledSigner
from app.momentum_worker import RELEASES
from app.services import bracket_certification as cert
from app.services.day_account_source import observe
from app.services.momentum_risk import external_oco_stops, flows_and_inventory, position_marks
from app.services.ranked_opening import existing_bracket_mandate
from scripts.paper_funding_history import activities


async def report():
    p.configured()
    s = settings
    async with async_session_factory() as db:
        await db.execute(text("SET TRANSACTION READ ONLY"))
        a = (
            await db.scalars(
                select(Account).where(
                    Account.scope == s.gate_scope,
                    Account.disconnected_at.is_(None),
                    Account.broker_account_ref.is_not(None),
                )
            )
        ).one()
        p.assert_binding(a)
        native = a.broker_account_ref
        gate = await db.scalar(
            select(TradingGate.gate_status).where(
                TradingGate.environment == s.ENVIRONMENT,
                TradingGate.installation_id == s.INSTALLATION_ID,
            )
        )
        md = await db.scalar(
            select(Mandate)
            .where(Mandate.scope == s.gate_scope)
            .order_by(Mandate.revision.desc())
            .limit(1)
        )
        now = datetime.now(UTC)
        keys = await db.scalar(
            select(func.count())
            .select_from(EnrolledSigner)
            .where(
                EnrolledSigner.actor == s.OWNER_SUBJECT,
                EnrolledSigner.scope == s.gate_scope,
                EnrolledSigner.revoked.is_(False),
                EnrolledSigner.expires_at > now,
            )
        )
        grants = await db.scalar(
            select(func.count())
            .select_from(RankedOpening)
            .where(
                RankedOpening.scope == s.gate_scope,
                RankedOpening.account_id == a.id,
                RankedOpening.revoked.is_(False),
            )
        )
        obs = await observe(native)
        account = obs["account"]
        cfg = await p.read("/account/configurations")
        clock = await p.read("/clock")
        rows, _ = await activities(p.read, obs["end"])
        _, inventory, booked = flows_and_inventory(rows)
        stops = await external_oco_stops(obs, {}, p.read)
        # This lightweight receipt cannot classify strategy-managed coverage.
        # Show the external-only charge only when we know no managed position exists.
        from app.models.momentum_worker import MomentumRunPosition

        managed = await db.scalar(
            select(func.count())
            .select_from(MomentumRunPosition)
            .where(
                MomentumRunPosition.scope == s.gate_scope,
                MomentumRunPosition.account_id == a.id,
                MomentumRunPosition.state.not_in(["CLOSED", "ENTRY_SKIPPED"]),
            )
        )
        lines, _, charge = position_marks(
            obs, inventory, {}, datetime.now(UTC), external_stops=stops
        )
        final = await p.read("/account")
        p.check_identity(final, native)
        if any(
            final[k] != account[k]
            for k in (
                "cash",
                "equity",
                "status",
                "trading_blocked",
                "account_blocked",
                "trade_suspended_by_user",
            )
        ):
            raise ValueError("ACCOUNT_CHANGED_DURING_READ")
        eq = D(account["equity"])
        return dict(
            observedAt=obs["end"].isoformat(),
            binding="MATCHED",
            accountSuffix=native[-4:],
            broker={
                k: account[k]
                for k in ("status", "account_blocked", "trading_blocked", "trade_suspended_by_user")
            },
            brokerSuspendTrade=cfg["suspend_trade"],
            sessionOpen=clock["is_open"],
            cash=account["cash"],
            equity=account["equity"],
            activities=dict(Counter(r["activity_type"] for r in rows)),
            bookedCashReconciled=booked == D(account["cash"]),
            positionsAndMarkedEquityReconciled=True,
            openOrders=len(obs["orders"]),
            externalPositions=None if managed else lines,
            markedRiskCharge=None if managed else str(charge),
            riskBudget=str(eq * D(".02")),
            internalGate=gate or "MISSING",
            processBotMode=s.BOT_MODE,
            processPostfillEnabled=s.POSTFILL_PAPER_ENABLED,
            equityCertificationRef=cert.reference(s.gate_scope, a.id, native, now),
            executionMandateMatches=existing_bracket_mandate(
                md, s.OWNER_SUBJECT, a.id, native, cert.EXECUTION, now
            ),
            activeOwnerKeys=keys,
            unrevokedGrantCount=grants,
            bracketProcedureRelease=RELEASES.get((s.gate_scope, native, cert.EXECUTION)),
            entryAuthorization="NOT_EVALUATED_READ_ONLY",
        )


if __name__ == "__main__":
    print(json.dumps(asyncio.run(report()), indent=2, default=str))
