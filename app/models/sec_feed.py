"""Scoped immutable SEC source snapshots and accession index."""

from datetime import date, datetime

from sqlalchemy import Date, DateTime, ForeignKey, Integer, LargeBinary, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class SecBatch(Base):
    __tablename__ = "sec_batches"
    __table_args__ = (UniqueConstraint("scope", "mode", "day"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope: Mapped[str] = mapped_column(String(256))
    mode: Mapped[str] = mapped_column(String(8))
    day: Mapped[date] = mapped_column(Date)
    source: Mapped[str] = mapped_column(String(256))
    sha256: Mapped[str] = mapped_column(String(64))
    count: Mapped[int] = mapped_column(Integer)
    payload: Mapped[bytes] = mapped_column(LargeBinary)
    received: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SecFilingIndex(Base):
    __tablename__ = "sec_filing_index"
    __table_args__ = (UniqueConstraint("scope", "mode", "cik", "accession"),)
    batch_id: Mapped[str] = mapped_column(ForeignKey("sec_batches.id"), primary_key=True)
    cik: Mapped[str] = mapped_column(String(10), primary_key=True)
    accession: Mapped[str] = mapped_column(String(20), primary_key=True)
    scope: Mapped[str] = mapped_column(String(256))
    mode: Mapped[str] = mapped_column(String(8))
    symbol: Mapped[str] = mapped_column(String(16))


class SecUniverse(Base):
    __tablename__ = "sec_universes"
    __table_args__ = (UniqueConstraint("scope", "mode", "effective"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope: Mapped[str] = mapped_column(String(256))
    mode: Mapped[str] = mapped_column(String(8))
    effective: Mapped[date] = mapped_column(Date)
    payload: Mapped[bytes] = mapped_column(LargeBinary)
    received: Mapped[datetime] = mapped_column(DateTime(timezone=True))
