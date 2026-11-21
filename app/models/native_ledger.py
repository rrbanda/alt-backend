from sqlalchemy import JSON, DateTime, ForeignKey, String
from sqlalchemy.orm import mapped_column

from app.database import Base


class NativeOpening(Base):
    __tablename__ = "momentum_native_openings"
    native = mapped_column(String(64), primary_key=True)
    scope = mapped_column(String(256), unique=True, nullable=False)
    desk = mapped_column(ForeignKey("accounts.id"), unique=True, nullable=False)
    body = mapped_column(JSON, nullable=False)


class NativeMinute(Base):
    __tablename__ = "momentum_native_minutes"
    native = mapped_column(ForeignKey("momentum_native_openings.native"), primary_key=True)
    minute = mapped_column(DateTime(timezone=True), primary_key=True)
    body = mapped_column(JSON, nullable=False)
