from sqlalchemy import JSON, Date, ForeignKey, String
from sqlalchemy.orm import mapped_column

from app.database import Base


class EquityDay(Base):
    __tablename__ = "momentum_equity_days"
    scope = mapped_column(String(256), primary_key=True)
    account_id = mapped_column(ForeignKey("accounts.id"), primary_key=True)
    session = mapped_column(Date, primary_key=True)
    digest = mapped_column(String(64), nullable=False)
    body = mapped_column(JSON, nullable=False)


class MomentumRiskRead(Base):
    __tablename__ = "momentum_risk_reads"
    id = mapped_column(String(64), primary_key=True)
    scope = mapped_column(String(256), nullable=False, index=True)
    account_id = mapped_column(ForeignKey("accounts.id"), nullable=False)
    body = mapped_column(JSON, nullable=False)
