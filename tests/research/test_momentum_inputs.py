from datetime import date, datetime, timedelta
from decimal import Decimal as D
from hashlib import sha256
import json

import pytest
from app.research import alt_mom as m, momentum_portfolio as port
from app.services.momentum_calendar import earnings_due
from scripts.capture_momentum_session import calendar_rows, listing
from tests.research.test_momentum_portfolio import sample, following


def test_source_vintages_and_incomplete_calendar(tmp_path):
    d = date(2026, 11, 23)
    now = datetime(2026, 11, 23, 15, 41, tzinfo=m.ET)
    raw = b"Symbol|Security Name|Test Issue|ETF\nEX|Example Common Stock|N|N\nFX|Example fund|N|Y\nFile Creation Time: 1123202615:30|||\n"
    assert listing(raw, False, d) == {"EX"}
    with pytest.raises(ValueError, match="DATED_DIRECTORY"):
        listing(raw, False, d - timedelta(days=1))
    with pytest.raises(ValueError, match="UNVERIFIED"):
        calendar_rows(
            json.dumps(
                dict(status=dict(rCode=200), data=dict(asOf="Mon, Nov 23, 2026", rows=None))
            ).encode(),
            d,
        )
    root = tmp_path
    (root / "sources").mkdir()
    raw = json.dumps(
        dict(
            observedAt=now.isoformat(), symbols={"2026-11-23": [], "2026-11-24": ["EX"]}, unknown=[]
        )
    ).encode()
    key = sha256(raw).hexdigest()
    (root / "sources" / key).write_bytes(raw)
    (root / "earnings-latest.json").write_text(json.dumps(dict(digest=key)))
    assert earnings_due("EX", now, root=root) and not earnings_due("OTHER", now, root=root)
    with pytest.raises(ValueError):
        earnings_due("EX", now + timedelta(minutes=21), root=root)


def test_corporate_action_entitlement_is_not_immediately_spendable():
    s = sample()
    base = s.days[0]
    first = base.model_copy(update=dict(tape=base.tape[:3], closingMarks={"other": D("114")}))
    second = following(first)
    t = datetime.combine(second.session, datetime.min.time(), m.ET).replace(hour=9, minute=45)
    q = first.opening[0].model_copy(
        update=dict(asOf=t, receivedAt=t, validUntil=t + timedelta(seconds=1))
    )
    e = port.CorporateAction(
        id="div1",
        assetId="other",
        kind="CASH_DIVIDEND",
        exDate=second.session,
        knownAt=t - timedelta(days=1),
        sourceRef="fixture:announcement",
        cashPerShare=".50",
        payable=second.session + timedelta(days=3),
    )
    second = second.model_copy(
        update=dict(actions=(e,), actionAffectedAssets=("other",), opening=(q,))
    )
    r = port.replay(s.model_copy(update=dict(days=(first, second))))
    assert (
        r["equityCurve"][1]["settledCash"] == r["equityCurve"][0]["settledCash"]
        and D(r["equityCurve"][1]["unsettledProceeds"]) == 1
    )
    split = e.model_copy(update=dict(kind="SPLIT", oldRate=1, newRate=2))

    def run(event):
        changed = second.model_copy(
            update=dict(
                actions=(event,),
                closingMarks={"other": D(57)},
                opening=(q.model_copy(update=dict(bid=D(57), ask=D("57.01"))),),
            )
        )
        return port.replay(s.model_copy(update=dict(days=(first, changed))))

    with pytest.raises(ValueError, match="SPLIT_PROTECTION"):
        run(split)
    p = r["equityCurve"][0]["positionLedger"]["other"]
    verified = split.model_copy(
        update=dict(
            confirmedStop=D(p["stop"]) / 2,
            confirmedTarget=D(p["target"]) / 2,
            protectionRef="fixture:verified-rescale",
        )
    )
    revised = run(verified)["equityCurve"][1]["positionLedger"]["other"]
    assert revised["owned"] == 4 and D(revised["stop"]) * 2 == D(p["stop"])
