import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import rfc8785
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.config import settings
from app.services.auction_gateway import qualified_window
from app.services.auction_plan import choose


def test_reviewed_window_requires_independent_signature_and_exact_native_binding(
    tmp_path, monkeypatch
):
    signer = Ed25519PrivateKey.generate()
    public = signer.public_key().public_bytes_raw().hex()
    path = tmp_path / "release.json"
    monkeypatch.setattr(settings, "ENVIRONMENT", "paper")
    monkeypatch.setattr(settings, "PAPER_CLS_REVIEW_PUBLIC_KEY", public)
    monkeypatch.setattr(settings, "PAPER_CLS_RELEASE_FILE", str(path))
    monkeypatch.setattr(
        settings,
        "STRATEGY_GRANT_PUBLIC_KEY",
        Ed25519PrivateKey.generate().public_key().public_bytes_raw().hex(),
    )
    close = datetime(2025, 11, 28, 18, tzinfo=UTC)
    e = SimpleNamespace(
        scope="paper:fixture", terms=dict(account="account", asset="asset", symbol="EX")
    )
    body = dict(
        **e.terms,
        scope=e.scope,
        profile="ALPACA_PAPER_US_EQUITY_CLS_V1",
        sessionClose=close.isoformat(),
        start=(close - timedelta(minutes=18)).isoformat(),
        cutoff=(close - timedelta(minutes=12)).isoformat(),
        evidenceRef="offline-window-test",
    )
    packet = dict(terms=body, signature=signer.sign(rfc8785.dumps(body)).hex())
    assert qualified_window(e, close) is None
    path.write_text(json.dumps(packet))
    assert qualified_window(e, close)[1] == close - timedelta(minutes=12)
    assert qualified_window(e, close + timedelta(days=1)) is None
    monkeypatch.setattr(settings, "STRATEGY_GRANT_PUBLIC_KEY", public)
    assert qualified_window(e, close) is None
    monkeypatch.setattr(settings, "STRATEGY_GRANT_PUBLIC_KEY", "00" * 32)
    body["asset"] = "other"
    path.write_text(json.dumps(packet))
    assert qualified_window(e, close) is None


def test_lost_cancel_and_unattributed_cancel_cannot_yield_an_auction_order():
    inputs = dict(
        parent_status="filled",
        filled=D(20),
        owned=D(20),
        open_sells=["stop"],
        stops=[("stop", "new", D(20), D(0))],
        cancel_claims={"stop"},
        close_claimed=False,
    )
    assert choose(**inputs).action == "LOOKUP_CANCEL"
    assert (
        choose(
            **(
                inputs
                | dict(
                    open_sells=[], stops=[("stop", "canceled", D(20), D(0))], cancel_claims=set()
                )
            )
        ).action
        == "UNATTRIBUTED_CANCEL"
    )
