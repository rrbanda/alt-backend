"""Offline, content-pinned AR-001/006 sample. No holdout reads or broker transport."""

import json
from collections import Counter
from datetime import UTC, date, datetime
from decimal import Decimal as D
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

from app.research.alt_mom import ET, technical_screen
from app.research.momentum_vintage import SAMPLE

PILOT = "4a6b46df024fe20f0a18af8137f90d80df90aaf7b614392167648ae7bc371694"
WARMUP = "9ed2b2ecd482a65314f40869ef6978ca8ed20e70fa9ac73ad128db6ce2bfea5e"
DEV = "8069ef917c6a7a8b9f22588dc0b2c88142d0312693217b321dff684e4a245a3e"


def load(root, ref):
    raw = (root / ref if (root / ref).is_file() else root / (ref + ".json")).read_bytes()
    if sha256(raw).hexdigest() != ref:
        raise ValueError("EVIDENCE_CHANGED")
    return json.loads(raw)


def review(root):
    x = load(root, PILOT)
    dates = x["days"]
    rows = {}
    for page in x["fullPages"]:
        for symbol, bs in page["bars"].items():
            dst = rows.setdefault(symbol, {})
            for b in bs:
                d = datetime.fromisoformat(b["t"]).astimezone(ET).date().isoformat()
                if d in dst:
                    raise ValueError("DUPLICATE_BAR")
                dst[d] = SimpleNamespace(
                    close=D(b["c"]), low=D(b["l"]), high=D(b["h"]), volume=b["v"]
                )
    spy = [rows["SPY"][d] for d in dates]
    passed = []
    missing = []
    fail = Counter()
    for s in x["passedShort"]:
        if not set(dates) <= rows.get(s, {}).keys():
            missing.append(s)
            continue
        reasons, _ = technical_screen([rows[s][d] for d in dates], spy)
        fail.update(reasons)
        if not reasons:
            passed.append(s)
    y = load(root, WARMUP)["chart"]["result"][0]
    prices = {
        datetime.fromtimestamp(t, UTC).astimezone(ET).date(): D(str(c)).quantize(D(".01"))
        for t, c in zip(y["timestamp"], y["indicators"]["quote"][0]["close"], strict=True)
    }
    from app.research.alt_mom import schedule

    warm = [d for d in schedule(date(2014, 12, 1), date(2015, 12, 31)) if d.year == 2015]
    assert len(warm) == 252 and set(warm) <= prices.keys()
    bars = load(root.parent / "alt-mom-baseline-2016-25", DEV)["bars"]
    sip = {datetime.fromisoformat(b["t"]).astimezone(ET).date(): D(b["c"]) for b in bars}
    dates2 = warm + sorted(sip)
    full = [prices[d] for d in warm] + [sip[d] for d in sorted(sip)]
    flags = {
        d: full[i] * 200 > sum(full[i - 199 : i + 1])
        for i, d in enumerate(dates2)
        if i >= len(warm)
    }
    return dict(
        diagnosticOnly=True,
        regimePermitted=sum(flags.values()),
        regimeBlocked=len(flags) - sum(flags.values()),
        sample={
            str(d): {"case": v, "regime": flags[d], "verifiedSignals": None}
            for d, v in SAMPLE.items()
        },
        listings=len(x["symbols"]),
        missingShort=x["missingShort"],
        passedShort=len(x["passedShort"]),
        missingFull=missing,
        technicalPass=passed,
        overlappingTechnicalFailures=dict(fail),
    )


if __name__ == "__main__":
    print(
        json.dumps(
            review(Path.home() / ".local/share/alpharadar/research/alt-mom-pit-sample-v1"), indent=2
        )
    )
