from sqlalchemy import JSON, ForeignKey, String
from sqlalchemy.orm import mapped_column

from app.database import Base


class MomentumRunPosition(Base):
    __tablename__ = "momentum_run_positions"
    id = mapped_column(String(64), primary_key=True)
    scope = mapped_column(String(256), nullable=False, index=True)
    account_id = mapped_column(ForeignKey("accounts.id"), nullable=False)
    terms = mapped_column(JSON, nullable=False)
    state = mapped_column(String(64), nullable=False)
    observation = mapped_column(JSON)


class MomentumWrite(Base):
    __tablename__ = "momentum_writes"
    id = mapped_column(String(48), primary_key=True)
    position_id = mapped_column(ForeignKey("momentum_run_positions.id"), nullable=False, index=True)
    command = mapped_column(JSON, nullable=False)


class MomentumObservation(Base):
    __tablename__ = "momentum_worker_observations"
    id = mapped_column(String(64), primary_key=True)
    position_id = mapped_column(ForeignKey("momentum_run_positions.id"), nullable=False, index=True)
    receipt = mapped_column(JSON, nullable=False)
