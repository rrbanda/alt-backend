"""AR-002/003: immutable protection dispatch identities for confirmed momentum fills."""

from sqlalchemy import JSON, Date, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class MomentumOcoAttempt(Base):
    __tablename__ = "momentum_oco_attempts"
    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    scope: Mapped[str] = mapped_column(String(256), index=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"))
    parent_id: Mapped[str] = mapped_column(String(64), index=True)
    terms: Mapped[dict] = mapped_column(JSON)
    state: Mapped[str] = mapped_column(String(24))
    observation: Mapped[dict | None] = mapped_column(JSON)


class MomentumSessionLedger(Base):
    __tablename__ = "momentum_simulation_sessions"
    scope = mapped_column(String(256), primary_key=True)
    study = mapped_column(String(64), primary_key=True)
    session = mapped_column(Date, primary_key=True)
    digest = mapped_column(String(64), nullable=False)
    receipt = mapped_column(JSON, nullable=False)
