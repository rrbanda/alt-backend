"""Read locally captured earnings observations. Never infer coverage from an empty directory."""

import json
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path

from app.config import settings
from app.research.alt_mom import ET, schedule


def earnings_due(symbol, now, *, entry=False, root=None):
    if not root and not settings.ALT_MOM_SCAN_ARCHIVE:
        raise ValueError("MOM_EARNINGS_UNKNOWN")
    path = Path(root or settings.ALT_MOM_SCAN_ARCHIVE)
    day = now.astimezone(ET).date()
    days = [d for d in schedule(day, day) if d >= day][: 8 if entry else 2]
    try:
        index = json.loads((path / "earnings-latest.json").read_bytes())
        ref = index["digest"]
        if len(ref) != 64 or any(c not in "0123456789abcdef" for c in ref):
            raise ValueError()
        raw = (path / "sources" / ref).read_bytes()
        if sha256(raw).hexdigest() != ref:
            raise ValueError()
        data = json.loads(raw)
        if (
            not timedelta(0)
            <= now - datetime.fromisoformat(data["observedAt"])
            <= timedelta(minutes=20)
        ):
            raise ValueError()
        if data["unknown"] or not all(str(d) in data["symbols"] for d in days):
            raise ValueError()
        return any(symbol in data["symbols"][str(d)] for d in days)
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise ValueError("MOM_EARNINGS_UNKNOWN") from exc
