from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

_NUMERIC = Numeric(38, 18)


class Holding(Base):
    __tablename__ = "holdings"
    __table_args__ = (
        UniqueConstraint(
            "scope",
            "account_id",
            "instrument_id",
            "source_id",
            name="uq_holding_scope_acct_instr_src",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope: Mapped[str] = mapped_column(String(256), nullable=False, index=True)
    account_id: Mapped[str] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    instrument_id: Mapped[str] = mapped_column(String(128), nullable=False)
    display_ticker: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # C2: numeric(38,18) with named unit
    quantity: Mapped[object] = mapped_column(_NUMERIC, nullable=False)  # unit: shares
    cost_basis: Mapped[object] = mapped_column(_NUMERIC, nullable=False)  # unit: USD/share
    as_of_utc: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source_id: Mapped[str] = mapped_column(String(256), nullable=False)
    # UNKNOWN when unset — never coerced to cash (H3)
    classification: Mapped[str | None] = mapped_column(String(32), nullable=True)


class TaxLot(Base):
    __tablename__ = "tax_lots"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    holding_id: Mapped[str] = mapped_column(
        ForeignKey("holdings.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    lot_date: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    quantity: Mapped[object] = mapped_column(_NUMERIC, nullable=False)  # unit: shares
    cost_basis_per_share: Mapped[object] = mapped_column(
        _NUMERIC, nullable=False
    )  # unit: USD/share
