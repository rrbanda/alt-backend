from sqlalchemy import JSON, Boolean, Date, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import mapped_column

from app.database import Base


class RankedOpening(Base):
    __tablename__ = "momentum_ranked_openings"
    __table_args__ = (
        UniqueConstraint("scope", "account_id", "session", name="uq_mom_ranked_session"),
    )
    id = mapped_column(String(64), primary_key=True)
    scope = mapped_column(String(256), nullable=False)
    account_id = mapped_column(ForeignKey("accounts.id"), nullable=False)
    session = mapped_column(Date, nullable=False)
    body = mapped_column(JSON, nullable=False)
    approval = mapped_column(JSON(none_as_null=True))
    revoked = mapped_column(Boolean, nullable=False)
    state = mapped_column(String(32), nullable=False)
    result = mapped_column(JSON)
