from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.brokers import alpaca_paper as paper
from app.config import settings


@pytest.mark.parametrize(
    "env,mode,url",
    [
        ("live", "PAPER", paper.PAPER),
        ("paper", "LIVE", paper.PAPER),
        ("paper", "PAPER", "https://api.alpaca.markets"),
        ("test", "PAPER", paper.PAPER),
    ],
)
async def test_no_network_for_unqualified_deployment(monkeypatch, env, mode, url):
    for k, v in dict(
        ENVIRONMENT=env,
        TRADING_MODE=mode,
        ALPACA_BASE_URL=url,
        ALPACA_KEY_ID="fixture",
        ALPACA_SECRET_KEY="fixture",
        ALPACA_EXPECTED_ACCOUNT_NUMBER="fixture",
    ).items():
        monkeypatch.setattr(settings, k, v)
    network = AsyncMock()
    monkeypatch.setattr(paper, "run_in_threadpool", network)
    with pytest.raises(HTTPException) as err:
        await paper.read("/account")
    assert err.value.detail["error"] == "ALPACA_PAPER_NOT_CONFIGURED"
    network.assert_not_called()
