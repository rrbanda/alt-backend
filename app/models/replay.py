from typing import Any

from sqlalchemy import JSON, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class DecisionReplay(Base):
    __tablename__ = "decision_replays"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scope: Mapped[str] = mapped_column(String(256))
    actor: Mapped[str] = mapped_column(String(256))
    mode: Mapped[str] = mapped_column(String(8))
    packet: Mapped[dict[str, Any]] = mapped_column(JSON)
    verdict: Mapped[dict[str, Any]] = mapped_column(JSON)
