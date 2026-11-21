from datetime import datetime

from sqlalchemy import JSON, BigInteger, DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class ExternalAction(Base):
    __tablename__ = "external_actions"
    __table_args__ = (UniqueConstraint("scope", "desk", "nonce"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope: Mapped[str] = mapped_column(String(256))
    desk: Mapped[str] = mapped_column(ForeignKey("accounts.id"))
    nonce: Mapped[str] = mapped_column(String(36))
    terms: Mapped[dict] = mapped_column(JSON)
    signature: Mapped[str] = mapped_column(String(128))


class ExternalSlot(Base):
    __tablename__ = "external_action_slots"
    native: Mapped[str] = mapped_column(String(36), primary_key=True)
    asset: Mapped[str] = mapped_column(String(36), primary_key=True)
    action: Mapped[str] = mapped_column(ForeignKey("external_actions.id"), unique=True)


class ExternalAttempt(Base):
    __tablename__ = "external_action_attempts"
    action: Mapped[str] = mapped_column(ForeignKey("external_actions.id"), primary_key=True)


class ExternalEvent(Base):
    __tablename__ = "external_action_events"
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    action: Mapped[str] = mapped_column(ForeignKey("external_actions.id"), index=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    body: Mapped[dict] = mapped_column(JSON)
