from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

_NUMERIC = Numeric(38, 18)


class Backtest(Base):
    __tablename__ = "backtests"
    __table_args__ = (
        CheckConstraint(
            "status IN ('PENDING','RUNNING','COMPLETED','FAILED')", name="ck_backtest_status"
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    strategy_id: Mapped[str] = mapped_column(
        ForeignKey("strategies.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    dataset_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    date_range_start: Mapped[date] = mapped_column(Date, nullable=False)
    date_range_end: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING")
    gross_return: Mapped[object | None] = mapped_column(_NUMERIC, nullable=True)  # unit: USD
    net_return: Mapped[object | None] = mapped_column(_NUMERIC, nullable=True)    # unit: USD
    net_r: Mapped[object | None] = mapped_column(_NUMERIC, nullable=True)         # unit: fraction
    report_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
