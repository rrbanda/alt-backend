"""Historical issuer/security mapping, including former members; never infer from current ticker."""

from datetime import date
from pathlib import Path

from pydantic import Field, model_validator

from app.research.decisions import Frozen


class Interval(Frozen):
    cik: str = Field(pattern=r"^[0-9]{10}$")
    symbol: str = Field(pattern=r"^[A-Z][A-Z0-9.-]{0,15}$")
    start: date
    through: date
    knownAt: date

    @model_validator(mode="after")
    def valid(self):
        if self.start > self.through or self.knownAt > self.start:
            raise ValueError("Membership start must be known then")
        return self


class Universe(Frozen):
    sourceRef: str = Field(min_length=1)
    intervals: list[Interval] = Field(min_length=1)

    def at(self, cik, day):
        rows = [r for r in self.intervals if r.cik == cik and r.start <= day <= r.through]
        if len(rows) > 1:
            raise ValueError("Ambiguous CIK/security binding")
        return rows[0].symbol if rows else None

    @classmethod
    def load(cls, path: Path):
        return cls.model_validate_json(path.read_bytes())
