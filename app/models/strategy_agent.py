"""AR-001/006: scheduled research snapshots and their durable agent outbox."""

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import mapped_column

from app.database import Base


class AgentRun(Base):
    __tablename__ = "strategy_agent_runs"
    id = mapped_column(String(64), primary_key=True)
    scope = mapped_column(String(256), nullable=False)
    activation = mapped_column(ForeignKey("strategy_activations.id"), nullable=False, index=True)
    revision = mapped_column(Integer, nullable=False)
    slot = mapped_column(DateTime(timezone=True), nullable=False)
    baseline = mapped_column(JSON, nullable=False)


class Evaluation(Base):
    __tablename__ = "strategy_evaluations"
    id = mapped_column(String(64), primary_key=True)
    run = mapped_column(ForeignKey("strategy_agent_runs.id"), nullable=False, index=True)
    signal = mapped_column(String(64), nullable=False)
    packet = mapped_column(JSON, nullable=False)
    status = mapped_column(String(20), nullable=False, index=True)
    claimed = mapped_column(Boolean, nullable=False, default=False)
    expires = mapped_column(DateTime(timezone=True), nullable=False)
    finding = mapped_column(JSON, nullable=True)
    reason = mapped_column(String(100), nullable=True)
    news_review = mapped_column(JSON, nullable=True)
    decided_at = mapped_column(DateTime(timezone=True), nullable=True)
    news_ready_at = mapped_column(DateTime(timezone=True), nullable=True)
    claimed_at = mapped_column(DateTime(timezone=True), nullable=True)
    comparison = mapped_column(JSON(none_as_null=True), nullable=True)
    day_handoff = mapped_column(JSON(none_as_null=True), nullable=True)
