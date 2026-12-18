"""Private input from the account underwriter. No HTTP writer."""

from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class DayPreflight(Base):
    __tablename__ = "day_review_preflights"
    run_id: Mapped[str] = mapped_column(ForeignKey("strategy_agent_runs.id"), primary_key=True)
    sid: Mapped[str] = mapped_column(ForeignKey("signals.id"), primary_key=True)
    risk_id: Mapped[str] = mapped_column(ForeignKey("risk_snapshots.id"))
    terms: Mapped[dict[str, Any]] = mapped_column(JSON)


class FundingDelivery(Base):
    __tablename__ = "day_funding_deliveries"
    run_id = mapped_column(ForeignKey("strategy_agent_runs.id"), primary_key=True)
    sid = mapped_column(String(64), primary_key=True)
    scope = mapped_column(String(256), nullable=False)
    deadline = mapped_column(DateTime(timezone=True), nullable=False)
    state = mapped_column(String(16), nullable=False)
    reason = mapped_column(String(96))
    started = mapped_column(DateTime(timezone=True))
    finished = mapped_column(DateTime(timezone=True))
    ticket_id = mapped_column(ForeignKey("tickets.id"))
