import base64
import hashlib
import json
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.research import alt_mom as m
from app.research.decisions import digest
from app.services import swing_cost_statement
from app.services.momentum_archive import Archive
from scripts import capture_momentum_session as capture
from tests.research.test_alt_mom import batch


@pytest.mark.parametrize("missing", [False, True])
async def test_close_capture_from_full_supplier_and_native_pages(tmp_path, monkeypatch, missing):
    b = batch()
    day = b.session

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return b.decisionAt.astimezone(tz)

    monkeypatch.setattr(capture, "datetime", Clock)
    ids = {s: str(uuid4()) for s in ("MAP", "OAK")}
    key = Ed25519PrivateKey.generate()
    monkeypatch.setenv("ALT_MOM_MASTER_DIR", str(tmp_path))
    monkeypatch.setenv("ALT_MOM_MASTER_PUBLIC_KEY", key.public_key().public_bytes_raw().hex())
    source = b"fixture common stock security master"
    h = hashlib.sha256(source).hexdigest()
    (tmp_path / "sources").mkdir()
    (tmp_path / "sources" / h).write_bytes(source)
    data = json.dumps(
        dict(
            schemaVersion="US_LISTED_COMMON_ALPACA_PAPER_CLOSE_V1",
            session=str(day),
            asOf=b.decisionAt.isoformat(),
            coverage="ALL_US_LISTED_COMMON_INCLUDING_UNTRADEABLE",
            sourceSha256=h,
            listings=[
                dict(symbol=s, asset=i, firstTradingSession="2010-01-01") for s, i in ids.items()
            ],
        )
    ).encode()
    (tmp_path / (str(day) + ".sig")).write_bytes(key.sign(data))
    (tmp_path / (str(day) + ".json")).write_bytes(data)

    def fetch(url):
        if "calendar/earnings" in url:
            d = datetime.fromisoformat(url.split("=")[-1])
            return json.dumps(
                dict(status=dict(rCode=200), data=dict(asOf=d.strftime("%a, %b %d, %Y"), rows=[]))
            ).encode()
        other = "otherlisted" in url
        return (
            ("ACT Symbol" if other else "Symbol")
            + "|Security Name|Test Issue|ETF\n"
            + ("" if other else "".join(s + "|Fixture Common Stock|N|N\n" for s in ids))
            + "File Creation Time: "
            + day.strftime("%m%d%Y")
            + "18:00||||\n"
        ).encode()

    monkeypatch.setattr(capture, "fetch", fetch)

    async def read(path, params, **kwargs):
        if path == "/assets":
            return [
                dict(
                    symbol=s,
                    id=i,
                    tradable=True,
                    status="active",
                    exchange="NYSE",
                    **{"class": "us_equity"},
                )
                for s, i in ids.items()
            ]
        assert path == "/stocks/bars"
        out = {}
        for symbol in params["symbols"].split(","):
            history = b.spy if symbol == "SPY" else b.securities[0].bars
            out[symbol] = [
                dict(
                    t=x.knownAt.isoformat(),
                    o=str(x.open),
                    h=str(x.high),
                    l=str(x.low),
                    c=str(x.close),
                    v=x.volume,
                )
                for x in history
                if str(x.session) >= params["start"][:10]
                and not (missing and symbol == "OAK" and x.session == day)
            ]
        return dict(bars=out)

    monkeypatch.setattr(capture.market, "read", read)
    dest = tmp_path / "out"
    await capture.capture(day, dest)
    archive = Archive.model_validate_json((dest / (str(day) + ".json")).read_bytes())
    assert archive.universeComplete is (not missing)
    if not missing:
        assert [x["ticker"] for x in m.scan(archive.batch)["ranked"]] == ["MAP", "OAK"]


def test_statement_bound_to_complete_execution_set(tmp_path):
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes_raw().hex()
    p = dict(scope="paper:fixture", desk="desk", account="acct", id="position")
    ex = {"buy": "hash1", "sell": "hash2"}
    ref = digest([p["scope"], p["desk"], p["account"], p["id"], digest(ex)])
    source = b"fixture final cost statement"
    h = hashlib.sha256(source).hexdigest()
    path = tmp_path / "sources" / h
    path.parent.mkdir()
    path.write_bytes(source)
    r = dict(
        schemaVersion="PAPER_USD_FINAL_EXECUTION_COSTS_V1",
        basis="COMPLETE_ACTUALLY_POSTED_ATTRIBUTED_COSTS",
        position=p["id"],
        account=p["account"],
        scope=p["scope"],
        desk=p["desk"],
        executions=ex,
        charges=[dict(postingId="P1", executionId="sell", costUsd=".07")],
        totalUsd=".07",
        statementSha256=h,
    )

    def write(record):
        raw = json.dumps(record).encode()
        (tmp_path / (ref + ".json")).write_text(
            json.dumps(
                dict(
                    body=base64.b64encode(raw).decode(),
                    signature=base64.b64encode(key.sign(raw)).decode(),
                )
            )
        )

    write(r)
    assert str(swing_cost_statement.lookup(tmp_path, public, p, ex)[1]) == "0.07"
    for invalid in (
        dict(account="other"),
        dict(totalUsd="0"),
        dict(charges=r["charges"] * 2, totalUsd=".14"),
        dict(executions={"only": "subset"}),
    ):
        write(r | invalid)
        assert swing_cost_statement.lookup(tmp_path, public, p, ex) is None
    write(r)
    path.unlink()
    assert swing_cost_statement.lookup(tmp_path, public, p, ex) is None
